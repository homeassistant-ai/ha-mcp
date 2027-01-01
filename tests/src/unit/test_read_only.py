"""Test Read Only Mode enforcement (read_only.py) without a FastMCP boot.

Mirrors ``tests/src/unit/policy/test_middleware_gating.py``: drive
``ReadOnlyMiddleware.on_call_tool`` directly with a fake call_next, and
``ReadOnlyToolsTransform.list_tools``/``get_tool`` with fake Tool objects.
The live-settings read is patched at the ``ha_mcp.read_only`` import site.
"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.read_only import (
    READ_ONLY_EXEMPT_TOOLS,
    ReadOnlyMiddleware,
    ReadOnlyToolsTransform,
    is_read_safe,
    read_only_visible,
)


def make_tool(name: str, read_only: bool | None):
    annotations = (
        None if read_only is None else SimpleNamespace(read_only_hint=read_only)
    )
    return SimpleNamespace(name=name, annotations=annotations)


def make_context(name: str, arguments: dict | None = None):
    msg = MagicMock()
    msg.name = name
    msg.arguments = arguments or {}
    ctx = MagicMock()
    ctx.message = msg
    return ctx


CATALOG = [
    make_tool("ha_get_state", True),
    make_tool("ha_search", True),
    make_tool("ha_config_set_automation", False),
    make_tool("ha_restart", False),
    make_tool("ha_unannotated", None),
    make_tool("ha_manage_backup", False),
    make_tool("ha_manage_app", False),
    # #1991: ha_config_get_dashboard is now annotated readOnlyHint=True — it is
    # honestly read-only (the theme-guard bracket is disabled), so it is a plain
    # read tool, no longer a mixed read/write exemption.
    make_tool("ha_config_get_dashboard", True),
]


@pytest.fixture
def read_only_on(monkeypatch):
    monkeypatch.setattr(
        "ha_mcp.read_only.get_global_settings",
        lambda: SimpleNamespace(read_only_mode=True),
    )


@pytest.fixture
def read_only_off(monkeypatch):
    monkeypatch.setattr(
        "ha_mcp.read_only.get_global_settings",
        lambda: SimpleNamespace(read_only_mode=False),
    )


def make_middleware():
    return ReadOnlyMiddleware(list_tools=AsyncMock(return_value=CATALOG))


def expect_read_only_error(excinfo) -> dict:
    body = json.loads(excinfo.value.args[0])
    assert body["error"]["code"] == "READ_ONLY_MODE"
    assert body["read_only_mode"] is True
    return body


class TestHelpers:
    def test_read_only_annotated_tool_is_read_safe(self):
        assert is_read_safe(make_tool("ha_get_state", True))

    def test_write_annotated_tool_is_not_read_safe(self):
        assert not is_read_safe(make_tool("ha_restart", False))

    def test_missing_annotations_fail_closed(self):
        assert not is_read_safe(make_tool("ha_unannotated", None))

    def test_exempt_tool_stays_visible(self):
        assert read_only_visible(make_tool("ha_manage_backup", False))

    def test_write_tool_not_visible(self):
        assert not read_only_visible(make_tool("ha_restart", False))


class TestExemptionRules:
    """Argument-level write detection for the exempt mixed tools."""

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"scope": "edits", "action": "list"}, True),
            ({"scope": "edits", "action": "view", "backup_name": "x"}, True),
            # #1944: diff reads the snapshot and live config to compare, it
            # never mutates, so it stays callable in read-only mode.
            ({"scope": "edits", "action": "diff", "backup_name": "x"}, True),
            ({"scope": "edits", "action": "create"}, False),
            ({"scope": "edits", "action": "restore"}, False),
            ({"scope": "edits", "action": "delete"}, False),
            ({"scope": "snapshot", "action": "create"}, False),
            ({"scope": "snapshot", "action": "list"}, True),
            ({"scope": "snapshot", "action": "restore"}, False),
            ({"scope": "snapshot", "action": "configure"}, False),
            # #1861: snapshot deletion must stay blocked in read-only mode
            # even with confirm=True — confirm has no bearing on the
            # scope/action gate.
            ({"scope": "snapshot", "action": "delete"}, False),
            ({"scope": "snapshot", "action": "delete", "confirm": True}, False),
            ({}, False),
        ],
    )
    def test_manage_backup(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_backup"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"slug": "a0d7b954_nodered", "path": "/flows"}, True),
            ({"slug": "x", "path": "/api", "method": "GET"}, True),
            ({"slug": "x", "path": "/api", "method": "get"}, True),
            ({"slug": "x", "path": "/api", "method": "HEAD"}, True),
            ({"slug": "x", "path": "/api", "method": "options"}, True),
            ({"slug": "x", "path": "/api", "method": "POST"}, False),
            ({"slug": "x", "path": "/api", "method": "DELETE"}, False),
            ({"slug": "x", "action": "install"}, False),
            ({"slug": "x", "action": "stop"}, False),
            ({"action": "add_repository", "repository": "url"}, False),
            # check_updates installs nothing, but it still drives a Supervisor
            # job that rewrites cached store state — blocked like every action.
            ({"action": "check_updates"}, False),
            ({"slug": "x", "options": {"a": 1}}, False),
            ({"slug": "x", "boot": "auto"}, False),
            ({"slug": "x", "auto_update": True}, False),
            # auto_update=False is still a config write, not an absence.
            ({"slug": "x", "auto_update": False}, False),
            ({"slug": "x", "array_patch": {"path": "/flows"}}, False),
            ({"slug": "x", "path": "/ws", "websocket": True}, False),
        ],
    )
    def test_manage_addon(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_app"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"mode": "get"}, True),
            ({"mode": "set", "config": {}}, False),
            # dry_run=True previews validate/simulate without saving —
            # allowed so a read-only agent can still sanity-check a
            # proposed energy config.
            ({"mode": "set", "config": {}, "dry_run": True}, True),
            # Strict ``is True``: the middleware sees raw pre-validation
            # arguments, so truthy non-bools (which schema coercion may
            # turn into False before the tool runs) must fail closed.
            ({"mode": "set", "config": {}, "dry_run": "true"}, False),
            ({"mode": "set", "config": {}, "dry_run": 1}, False),
            ({"mode": "set", "config": {}, "dry_run": False}, False),
            ({}, False),
        ],
    )
    def test_manage_energy_prefs(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_energy_prefs"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({}, True),
            ({"command": "assist_pipeline/pipeline/get"}, True),
            ({"command": "tts/engine/voices", "data": {"engine_id": "x"}}, True),
            ({"command": "timer_list/item/list"}, True),
            ({"command": "wyoming/info"}, True),
            ({"command": "cloud/alexa/entities"}, True),
            # Its answer holds the Google PIN and the cloudhook URLs.
            ({"command": "cloud/status"}, False),
            ({"command": "cloud/webrtc/ice_servers"}, False),
            # It also raises or clears a repair issue.
            ({"command": "cloud/subscription"}, False),
            ({"command": "assist_pipeline/pipeline/update"}, False),
            ({"command": "assist_pipeline/run"}, False),
            ({"command": "assist_pipeline/device/capture"}, False),
            ({"command": "conversation/process", "data": {"text": "x"}}, False),
            ({"command": "timer_list.create_timer"}, False),
        ],
    )
    def test_manage_pipeline(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_pipeline"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({}, True),
            ({"llm_api": "knx"}, True),
            # An LLM API tool is judged in the call, by Core's annotation of it.
            ({"llm_api": "knx", "tool": "send_group_value_write", "data": {}}, True),
            ({"tool": "intent__HassTurnOn", "data": {"name": "light.a"}}, False),
            ({"tool": "vacuum__HassVacuumStart"}, False),
            ({"tool": ""}, False),
            ({"data": {"name": "light.a"}}, False),
            ({"llm_api": None, "tool": "intent__HassTurnOn"}, False),
        ],
    )
    def test_call_assist(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_call_assist"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"action": "get"}, True),
            ({"action": "set", "policy": {"rules": []}}, False),
            # ``action`` has no schema default, so an absent key is a
            # malformed call and must fail closed, not read.
            ({}, False),
        ],
    )
    def test_manage_security_policy(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_security_policy"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"list_saved": True}, True),
            ({"code": "print(1)", "justification": "x"}, False),
            ({"run_saved": "my_tool"}, False),
            ({"code": "print(1)", "save_as": "t", "justification": "x"}, False),
            # Defensive: the tool rejects this combination anyway, but
            # the read-only rule must not treat it as a pure read.
            ({"list_saved": True, "code": "print(1)"}, False),
            ({}, False),
        ],
    )
    def test_manage_custom_tool(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_custom_tool"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            # action defaults to "list" at the schema layer, so an absent
            # action key executes the list branch — a read.
            ({}, True),
            ({"action": "list"}, True),
            ({"action": "list", "include_skipped": True}, True),
            ({"action": "get", "entity_ids": ["update.core"]}, True),
            ({"action": "install", "groups": ["demo"]}, False),
            ({"action": "install", "entity_ids": ["update.x"]}, False),
            ({"action": "skip", "entity_ids": ["update.x"]}, False),
            ({"action": "clear_skipped", "entity_ids": ["update.x"]}, False),
            # Unknown actions fail closed.
            ({"action": "uninstall"}, False),
        ],
    )
    def test_manage_updates(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_updates"].blocked_write
        assert (rule(args) is None) is allowed

    @pytest.mark.parametrize(
        ("args", "allowed"),
        [
            ({"action": "list"}, True),
            ({"action": "list", "domain": "script"}, True),
            ({"action": "get", "path": "user/motion.yaml"}, True),
            # A pure render: core builds the standalone config in memory and
            # sends it back without touching the blueprint store or any
            # automation/script.
            ({"action": "substitute", "path": "user/motion.yaml", "input": {}}, True),
            # Writes stay blocked: import writes a blueprint file, save
            # overwrites one, delete unlinks one.
            ({"action": "import", "url": "https://example.com/bp.yaml"}, False),
            (
                {"action": "save", "path": "user/motion.yaml", "yaml": "blueprint:\n"},
                False,
            ),
            ({"action": "delete", "path": "user/motion.yaml", "confirm": True}, False),
            # ``action`` is required with no schema default, so an absent key
            # is a malformed call — fail closed, never a silent read.
            ({}, False),
            ({"action": "purge"}, False),
        ],
    )
    def test_manage_blueprints(self, args, allowed):
        rule = READ_ONLY_EXEMPT_TOOLS["ha_manage_blueprints"].blocked_write
        assert (rule(args) is None) is allowed


@pytest.mark.asyncio
class TestMiddleware:
    async def test_flag_off_passes_everything(self, read_only_off):
        mw = make_middleware()
        call_next = AsyncMock(return_value="ok")
        result = await mw.on_call_tool(
            make_context("ha_config_set_automation", {"alias": "x"}), call_next
        )
        assert result == "ok"

    async def test_read_tool_passes(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="state")
        result = await mw.on_call_tool(
            make_context("ha_get_state", {"entity_id": "light.x"}), call_next
        )
        assert result == "state"

    async def test_write_tool_blocked(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context("ha_config_set_automation", {"alias": "x"}), call_next
            )
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_config_set_automation"
        call_next.assert_not_called()

    async def test_unannotated_tool_blocked_fail_closed(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError):
            await mw.on_call_tool(make_context("ha_unannotated"), call_next)
        call_next.assert_not_called()

    async def test_unregistered_tool_passes_to_normal_error(self, read_only_on):
        """A name absent from the unfiltered catalog cannot execute
        anything — pass through so FastMCP raises its normal
        unknown-tool error instead of a misleading READ_ONLY_MODE one."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="unknown-tool-error")
        result = await mw.on_call_tool(make_context("ha_not_in_catalog"), call_next)
        assert result == "unknown-tool-error"

    async def test_empty_catalog_fails_closed(self, read_only_on):
        """A broken catalog lookup (empty list) must not fail open."""
        mw = ReadOnlyMiddleware(list_tools=AsyncMock(return_value=[]))
        call_next = AsyncMock()
        with pytest.raises(ToolError):
            await mw.on_call_tool(make_context("ha_anything"), call_next)
        call_next.assert_not_called()

    async def test_proxy_meta_tools_pass_through_without_envelope(self, read_only_on):
        from ha_mcp.policy.middleware import PROXY_META_TOOLS

        mw = make_middleware()
        call_next = AsyncMock(return_value="proxied")
        for name in PROXY_META_TOOLS:
            result = await mw.on_call_tool(make_context(name, {}), call_next)
            assert result == "proxied"

    async def test_search_tool_extra_name_is_not_treated_as_dispatch(
        self, read_only_on
    ):
        """ha_search_tools never dispatches, even when a caller adds name fields."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="search-results")

        result = await mw.on_call_tool(
            make_context(
                "ha_search_tools",
                {"query": "automation", "name": "ha_config_set_automation"},
            ),
            call_next,
        )

        assert result == "search-results"

    async def test_proxied_write_tool_blocked_with_inner_name(self, read_only_on):
        """ha_call_write_tool(name=<hidden write tool>) must produce the
        explanatory READ_ONLY_MODE error naming the INNER tool — the
        proxy's category cache no longer contains hidden tools, so
        without unwrapping the user would get a generic not-found."""
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_call_write_tool",
                    {"name": "ha_config_set_automation", "arguments": {"alias": "x"}},
                ),
                call_next,
            )
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_config_set_automation"
        call_next.assert_not_called()

    async def test_proxied_read_tool_passes(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="proxied-read")
        result = await mw.on_call_tool(
            make_context(
                "ha_call_read_tool",
                {"name": "ha_get_state", "arguments": {"entity_id": "light.x"}},
            ),
            call_next,
        )
        assert result == "proxied-read"

    async def test_proxied_exempt_write_action_blocked(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_call_write_tool",
                    {
                        "name": "ha_manage_backup",
                        "arguments": {"scope": "snapshot", "action": "create"},
                    },
                ),
                call_next,
            )
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_manage_backup"
        call_next.assert_not_called()

    async def test_proxied_exempt_read_action_passes(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="proxied-backups")
        result = await mw.on_call_tool(
            make_context(
                "ha_call_write_tool",
                {
                    "name": "ha_manage_backup",
                    "arguments": {"scope": "edits", "action": "list"},
                },
            ),
            call_next,
        )
        assert result == "proxied-backups"

    async def test_direct_call_on_a_retired_name_is_still_read_only_checked(
        self, read_only_on
    ):
        """The gate does not depend on the alias middleware running first.

        It normally does — it is registered ahead of this one — but a
        middleware inserted before it would leave the exemption lookup on a
        name it is not keyed on, and that miss passes the call rather than
        blocking it.
        """
        mw = make_middleware()
        call_next = AsyncMock()

        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_manage_addon", {"slug": "core_ssh", "action": "uninstall"}
                ),
                call_next,
            )

        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_manage_app"
        call_next.assert_not_called()

    async def test_proxied_call_on_a_retired_name_is_still_read_only_checked(
        self, read_only_on
    ):
        """A stale envelope name must not walk past the exemption.

        The exemptions are keyed on the tool's current name, and a miss does
        not fail closed here: classification calls the retired name unknown,
        unknown is not "write", and the call would pass through to the proxy,
        which resolves the rename and dispatches the write after all.
        """
        mw = make_middleware()
        call_next = AsyncMock()

        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_call_write_tool",
                    {
                        "name": "ha_manage_addon",
                        "arguments": {"slug": "core_ssh", "action": "uninstall"},
                    },
                ),
                call_next,
            )

        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_manage_app"
        call_next.assert_not_called()

    async def test_double_wrapped_proxy_envelope_unwrapped(self, read_only_on):
        """Mirror the proxy's own double-wrap recovery: a proxy call
        whose inner name is another proxy gets unwrapped to the real
        tool before the read-only decision."""
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_call_write_tool",
                    {
                        "name": "ha_call_write_tool",
                        "arguments": {
                            "name": "ha_config_set_automation",
                            "arguments": {"alias": "x"},
                        },
                    },
                ),
                call_next,
            )
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_config_set_automation"
        call_next.assert_not_called()

    async def test_exempt_tool_read_action_passes(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="backups")
        result = await mw.on_call_tool(
            make_context("ha_manage_backup", {"scope": "edits", "action": "list"}),
            call_next,
        )
        assert result == "backups"

    async def test_dashboard_config_read_passes_without_screenshot(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="dashboard")

        result = await mw.on_call_tool(
            make_context(
                "ha_config_get_dashboard",
                {"url_path": "wall-panel", "include_screenshot": False},
            ),
            call_next,
        )

        assert result == "dashboard"

    async def test_dashboard_config_screenshot_now_passes(self, read_only_on):
        """#1991 regression: ha_config_get_dashboard is now readOnlyHint=True,
        so an include_screenshot render is a plain read and must pass through in
        read-only mode (it was blocked by the now-removed exemption)."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="dashboard-with-screenshot")

        result = await mw.on_call_tool(
            make_context(
                "ha_config_get_dashboard",
                {"url_path": "wall-panel", "include_screenshot": True},
            ),
            call_next,
        )

        assert result == "dashboard-with-screenshot"

    async def test_proxied_dashboard_screenshot_now_passes(self, read_only_on):
        """#1991 regression: the same screenshot render routed through the call
        proxy must also pass — the read classification means ha_call_read_tool
        no longer hard-fails on it."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="proxied-dashboard-with-screenshot")

        result = await mw.on_call_tool(
            make_context(
                "ha_call_read_tool",
                {
                    "name": "ha_config_get_dashboard",
                    "arguments": {"include_screenshot": True},
                },
            ),
            call_next,
        )

        assert result == "proxied-dashboard-with-screenshot"

    async def test_exempt_tool_write_action_blocked(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_manage_backup", {"scope": "snapshot", "action": "restore"}
                ),
                call_next,
            )
        body = expect_read_only_error(excinfo)
        assert body["blocked_operation"]
        # The error must teach the LLM what remains available.
        assert "list" in body["error"]["message"]
        call_next.assert_not_called()

    async def test_exempt_rule_consulted_before_annotations(self, read_only_on):
        """Exempt tools never hit the annotation cache — their (write-
        annotated) catalog entry must not override the per-call rule."""
        list_tools = AsyncMock(return_value=CATALOG)
        mw = ReadOnlyMiddleware(list_tools=list_tools)
        call_next = AsyncMock(return_value="flows")
        result = await mw.on_call_tool(
            make_context("ha_manage_app", {"slug": "x", "path": "/flows"}),
            call_next,
        )
        assert result == "flows"
        list_tools.assert_not_called()


@pytest.mark.asyncio
class TestTransform:
    async def test_flag_off_returns_catalog_unchanged(self, read_only_off):
        transform = ReadOnlyToolsTransform()
        result = await transform.list_tools(CATALOG)
        assert list(result) == CATALOG

    async def test_flag_on_hides_write_tools(self, read_only_on):
        transform = ReadOnlyToolsTransform()
        names = {t.name for t in await transform.list_tools(CATALOG)}
        assert names == {
            "ha_get_state",
            "ha_search",
            "ha_manage_backup",
            "ha_manage_app",
            "ha_config_get_dashboard",
        }

    async def test_get_tool_hides_write_tool(self, read_only_on):
        transform = ReadOnlyToolsTransform()
        write_tool = make_tool("ha_restart", False)
        call_next = AsyncMock(return_value=write_tool)
        assert await transform.get_tool("ha_restart", call_next) is None

    async def test_get_tool_passes_read_and_exempt(self, read_only_on):
        transform = ReadOnlyToolsTransform()
        for tool in (
            make_tool("ha_get_state", True),
            make_tool("ha_manage_backup", False),
            make_tool("ha_config_get_dashboard", True),
        ):
            call_next = AsyncMock(return_value=tool)
            assert await transform.get_tool(tool.name, call_next) is tool

    async def test_get_tool_passthrough_when_off(self, read_only_off):
        transform = ReadOnlyToolsTransform()
        write_tool = make_tool("ha_restart", False)
        call_next = AsyncMock(return_value=write_tool)
        assert await transform.get_tool("ha_restart", call_next) is write_tool


class TestExemptTableContract:
    def test_exempt_table_pins_expected_tools(self):
        """The exempt set is a reviewed contract — additions/removals
        must be deliberate (each entry means 'this tool stays callable
        in read-only mode')."""
        assert set(READ_ONLY_EXEMPT_TOOLS) == {
            "ha_manage_backup",
            "ha_manage_app",
            "ha_manage_energy_prefs",
            "ha_manage_pipeline",
            "ha_call_assist",
            "ha_manage_custom_tool",
            "ha_manage_radio",
            "ha_manage_updates",
            "ha_manage_security_policy",
            "ha_manage_theme",
            "ha_manage_blueprints",
            "ha_manage_logs",
        }

    def test_every_exemption_describes_whats_allowed(self):
        for name, exemption in READ_ONLY_EXEMPT_TOOLS.items():
            assert exemption.allowed, name


@pytest.mark.asyncio
class TestLiveFlip:
    """One middleware + one transform, flipping the live flag through a
    mutable holder — exercises the no-restart standalone-mode path."""

    async def test_write_blocked_after_flag_flips_on_and_passes_again_off(
        self, monkeypatch
    ):
        holder = SimpleNamespace(read_only_mode=False)
        monkeypatch.setattr("ha_mcp.read_only.get_global_settings", lambda: holder)
        mw = make_middleware()
        transform = ReadOnlyToolsTransform()

        def write_ctx():
            return make_context("ha_config_set_automation", {"alias": "x"})

        # Flag OFF: write passes, catalog unfiltered.
        call_next = AsyncMock(return_value="ok")
        assert await mw.on_call_tool(write_ctx(), call_next) == "ok"
        assert {t.name for t in await transform.list_tools(CATALOG)} == {
            t.name for t in CATALOG
        }

        # Flip ON: write blocked, catalog filtered.
        holder.read_only_mode = True
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(write_ctx(), call_next)
        expect_read_only_error(excinfo)
        call_next.assert_not_called()
        filtered = {t.name for t in await transform.list_tools(CATALOG)}
        assert "ha_config_set_automation" not in filtered
        assert "ha_get_state" in filtered

        # Flip OFF again: write passes once more.
        holder.read_only_mode = False
        call_next = AsyncMock(return_value="ok-again")
        assert await mw.on_call_tool(write_ctx(), call_next) == "ok-again"


@pytest.mark.asyncio
class TestRaisingCatalog:
    async def test_catalog_lookup_raise_blocks_call_fail_closed(self, read_only_on):
        """If the unfiltered-catalog lookup raises, the middleware must
        block with READ_ONLY_MODE rather than let the exception propagate
        opaquely or fail open."""
        mw = ReadOnlyMiddleware(list_tools=AsyncMock(side_effect=RuntimeError("boom")))
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(make_context("ha_anything"), call_next)
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_anything"
        call_next.assert_not_called()


@pytest.mark.asyncio
class TestStringEnvelopeProxy:
    """The proxy tolerates ``arguments`` as a JSON string and parses it
    after this middleware runs, so the middleware must coerce it too."""

    async def test_string_envelope_write_blocked_with_inner_name(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(
                make_context(
                    "ha_call_write_tool",
                    {
                        "name": "ha_manage_app",
                        "arguments": '{"slug": "x", "action": "install"}',
                    },
                ),
                call_next,
            )
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_manage_app"
        call_next.assert_not_called()

    async def test_string_envelope_exempt_read_passes(self, read_only_on):
        mw = make_middleware()
        call_next = AsyncMock(return_value="energy-config")
        result = await mw.on_call_tool(
            make_context(
                "ha_call_read_tool",
                {"name": "ha_manage_energy_prefs", "arguments": '{"mode": "get"}'},
            ),
            call_next,
        )
        assert result == "energy-config"

    async def test_unparseable_string_envelope_passes_through(self, read_only_on):
        """``arguments='not json'`` is a malformed envelope — pass through
        so the proxy raises its own VALIDATION error (nothing dispatched,
        nothing written)."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="proxy-validation-error")
        result = await mw.on_call_tool(
            make_context(
                "ha_call_write_tool",
                {"name": "ha_manage_app", "arguments": "not json"},
            ),
            call_next,
        )
        assert result == "proxy-validation-error"

    async def test_non_object_json_string_envelope_passes_through(self, read_only_on):
        """A JSON string that parses to a non-object (e.g. a list) is also
        malformed — pass through to the proxy's own validation."""
        mw = make_middleware()
        call_next = AsyncMock(return_value="proxy-validation-error")
        result = await mw.on_call_tool(
            make_context(
                "ha_call_write_tool",
                {"name": "ha_manage_app", "arguments": "[1, 2]"},
            ),
            call_next,
        )
        assert result == "proxy-validation-error"


@pytest.mark.asyncio
class TestLateRegistration:
    async def test_rebuild_on_miss_blocks_late_registered_write_tool(
        self, read_only_on
    ):
        """A write tool registered after the first classification must be
        caught on the cache-miss rebuild (still fail-closed)."""
        new_write = make_tool("ha_late_write", False)
        list_tools = AsyncMock(side_effect=[CATALOG, [*CATALOG, new_write]])
        mw = ReadOnlyMiddleware(list_tools=list_tools)

        # Prime the cache with the original catalog (a known read tool).
        call_next = AsyncMock(return_value="state")
        assert (
            await mw.on_call_tool(
                make_context("ha_get_state", {"entity_id": "light.x"}), call_next
            )
            == "state"
        )

        # The late tool is a cache miss → rebuild picks up the second
        # catalog → classified write → blocked.
        call_next = AsyncMock()
        with pytest.raises(ToolError) as excinfo:
            await mw.on_call_tool(make_context("ha_late_write"), call_next)
        body = expect_read_only_error(excinfo)
        assert body["tool_name"] == "ha_late_write"
        call_next.assert_not_called()
