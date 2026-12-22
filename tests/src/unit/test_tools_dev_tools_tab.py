"""``ha_dev_manage_mcp_server`` list_tools / set_tool: the web UI's Tools tab.

The dev tools run on the real server (``_tools_dev_core.served``), so the tool
names they accept and list come from the server's own registry, and what they
save lands in the per-test data dir.
"""

import json
from contextlib import nullcontext
from functools import partial
from typing import Any, Literal

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.policy import persistence
from ha_mcp.policy.model import Policy, Predicate, Rule
from ha_mcp.policy.persistence import save_policy
from ha_mcp.tools.tools_dev import DevTools
from ha_mcp.utils.config_write_lock import get_config_write_lock
from ha_mcp.utils.data_paths import get_data_dir

from ._dev_tool_env import _isolated_env as _isolated_env
from ._dev_tool_env import _policy_access_on as _policy_access_on
from ._settings_ui_app import settings_http
from ._tools_dev_core import Supervisor, policy_rules, serve, tool_config
from ._tools_dev_core import served as served
from ._tools_dev_core import supervisor as supervisor


def _store_policy(
    *rules: Rule, rule_effect: Literal["require_approval", "allow"] = "require_approval"
) -> None:
    save_policy(get_data_dir(), Policy(rule_effect=rule_effect, rules=list(rules)))


class TestToolState:
    async def test_disabling_a_tool_is_saved_for_the_next_start(
        self, served: DevTools
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="disabled"
        )
        assert result["data"]["state"] == "disabled"
        assert result["data"]["restart_required"] is True
        assert tool_config() == {"tools": {"ha_write_file": "disabled"}, "llm_api": {}}

    async def test_a_stored_choice_can_be_changed(self, served: DevTools) -> None:
        stored = {
            "tools": {"ha_write_file": "disabled"},
            "llm_api": {"ha_write_file": False},
        }
        (get_data_dir() / "tool_config.json").write_text(json.dumps(stored))
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="enabled", llm_api=True
        )
        assert result["data"]["restart_required"] is True
        assert tool_config() == {
            "tools": {"ha_write_file": "enabled"},
            "llm_api": {"ha_write_file": True},
        }

    async def test_state_and_llm_api_are_saved_together(self, served: DevTools) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_search", state="pinned", llm_api=True
        )
        config = tool_config()
        assert config["tools"]["ha_search"] == "pinned"
        assert config["llm_api"]["ha_search"] is True

    async def test_a_tool_called_by_its_retired_name_is_found(
        self, served: DevTools
    ) -> None:
        """A stale catalog names the tool the way it was called before; the
        alias middleware runs a call on that name, so the same name arriving
        as data has to reach the same tool."""
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_manage_addon", state="disabled"
        )
        assert result["data"]["tool"] == "ha_manage_app"
        assert tool_config()["tools"] == {"ha_manage_app": "disabled"}

    async def test_a_tool_pinned_by_env_var_cannot_be_flipped(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("DISABLED_TOOLS", "ha_get_history")
        dev = DevTools(core_client, server=serve(monkeypatch, core_client))
        saved = tool_config()
        with pytest.raises(ToolError, match="Unset DISABLED_TOOLS"):
            await dev.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_history", state="pinned"
            )
        assert tool_config() == saved

    @pytest.mark.parametrize("change", [{"state": "pinned"}, {"llm_api": True}])
    async def test_the_stored_state_of_another_env_pinned_tool_is_kept(
        self,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        change: dict[str, Any],
    ) -> None:
        """It applies again once the env var is gone."""
        stored = {"ha_write_file": "disabled"}
        (get_data_dir() / "tool_config.json").write_text(json.dumps({"tools": stored}))
        monkeypatch.setenv("PINNED_TOOLS", "ha_write_file")
        dev = DevTools(core_client, server=serve(monkeypatch, core_client))
        await dev.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_get_history", **change
        )
        assert tool_config()["tools"]["ha_write_file"] == "disabled"

    async def test_set_tool_accepts_the_exposed_instance_name(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The catalog shows ``ha7_get_history``. Pinning that name must
        reach the same tool as ``ha_get_history``."""
        monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
        dev = DevTools(core_client, server=serve(monkeypatch, core_client))
        result = await dev.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha7_get_history", state="pinned"
        )
        assert result["data"]["state"] == "pinned"
        assert tool_config()["tools"]["ha_get_history"] == "pinned"

    async def test_a_best_practices_tool_stays_on_in_strict_mode(
        self, served: DevTools
    ) -> None:
        """Strict best-practices mode is on by default."""
        with pytest.raises(ToolError, match="strict best-practices"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_skill_guide", state="disabled"
            )

    async def test_strict_mode_saved_while_the_disable_waits_counts(
        self, served: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def save_strict_mode(on: bool) -> None:
            (get_data_dir() / "feature_flags.json").write_text(
                json.dumps({"enable_strict_mandatory_bps": on})
            )

        save_strict_mode(False)
        lock = get_config_write_lock()
        acquire = lock.acquire

        async def wait_for_the_other_save() -> bool:
            save_strict_mode(True)
            return await acquire()

        monkeypatch.setattr(lock, "acquire", wait_for_the_other_save)
        with pytest.raises(ToolError, match="strict best-practices"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_skill_guide", state="disabled"
            )

    async def test_what_another_process_saved_is_shown_but_waits_for_the_restart(
        self, served: DevTools
    ) -> None:
        """In stdio mode the settings page is a process of its own. Reading
        what it saved must not switch a mode on in the middle of a session."""
        running = get_global_settings()
        (get_data_dir() / "feature_flags.json").write_text(
            json.dumps({"read_only_mode": True, "fuzzy_threshold": 61})
        )
        listed = (await served.ha_dev_manage_mcp_server(action="list"))["data"]
        await served.ha_dev_manage_mcp_server(action="list_tools")
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="disabled"
        )
        assert listed["features"]["flags"]["read_only_mode"]["value"] is True
        advanced = {r["field"]: r["value"] for r in listed["advanced"]["fields"]}
        assert advanced["fuzzy_threshold"] == 61
        assert get_global_settings() is running
        assert running.read_only_mode is False

    @pytest.mark.parametrize("running", [True, False])
    async def test_in_the_app_the_saved_strict_mode_decides(
        self,
        core_client: HomeAssistantClient,
        supervisor: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        running: bool,
    ) -> None:
        """Both take effect at the next start, the disable and strict mode."""
        server = serve(monkeypatch, core_client)
        dev = DevTools(core_client, server=server)
        strict = "enable_strict_mandatory_bps"
        monkeypatch.setenv(strict.upper(), str(running).lower())
        reset_global_settings()
        supervisor.options = {"enable_mandatory_bps": True, strict: running}
        await dev.ha_dev_manage_mcp_server(
            action="set", setting=strict, value=not running
        )
        listed = (await dev.ha_dev_manage_mcp_server(action="list_tools"))["data"]
        assert listed["bps_locked_tools"] == ([] if running else ["ha_get_skill_guide"])
        assert ("ha_get_skill_guide" in listed["mandatory_tools"]) is not running

        async with settings_http(server) as http:
            page = await http.post(
                "/api/settings/tools",
                json={"states": {"ha_get_skill_guide": "disabled"}},
            )
        assert page.status_code == (200 if running else 409)

        (get_data_dir() / "tool_config.json").unlink(missing_ok=True)
        with (
            nullcontext()
            if running
            else pytest.raises(ToolError, match="strict best-practices")
        ):
            await dev.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_skill_guide", state="disabled"
            )
        saved = tool_config().get("tools", {}).get("ha_get_skill_guide")
        assert saved == ("disabled" if running else None)

    @pytest.mark.parametrize("running", [True, False])
    async def test_a_check_against_the_options_from_the_last_start_says_so(
        self,
        core_client: HomeAssistantClient,
        supervisor: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        running: bool,
    ) -> None:
        """Strict mode decides whether the skill guide may go, and it may have
        been saved the other way since the start. No other change depends on it."""
        monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", str(running).lower())
        reset_global_settings()
        server = serve(monkeypatch, core_client)
        dev = DevTools(core_client, server=server)
        supervisor.info_refusal = "the Supervisor is restarting"

        set_tool = partial(dev.ha_dev_manage_mcp_server, action="set_tool")
        guide = "ha_get_skill_guide"
        for unaffected in (
            await set_tool(tool="ha_call_service", state="disabled"),
            await set_tool(tool=guide, state="enabled"),
        ):
            assert "warnings" not in unaffected

        if running:
            with pytest.raises(ToolError) as refused:
                await set_tool(tool=guide, state="disabled")
            async with settings_http(server) as http:
                page = await http.post(
                    "/api/settings/tools", json={"states": {guide: "disabled"}}
                )
            answers = [str(refused.value), page.json()["error"]["message"]]
        else:
            answers = (await set_tool(tool=guide, state="disabled"))["warnings"]
        for answer in answers:
            assert "from the last start" in answer
            assert supervisor.info_refusal in answer

    async def test_a_mandatory_tool_cannot_be_disabled(self, served: DevTools) -> None:
        """The web UI locks its row, and startup would silently re-enable it:
        a saved disable would be a misleading success."""
        with pytest.raises(ToolError, match="mandatory"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_search", state="disabled"
            )
        assert tool_config() == {}

    @pytest.mark.parametrize("tool", ["ha_search", "ha_get_skill_guide"])
    async def test_a_stored_disable_of_a_mandatory_tool_can_be_sent_back(
        self, served: DevTools, tool: str
    ) -> None:
        """As on the settings page; the answer says the tool stays on."""
        stored = {"tools": {tool: "disabled"}}
        (get_data_dir() / "tool_config.json").write_text(json.dumps(stored))
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool=tool, state="disabled"
        )
        assert result["data"]["restart_required"] is False
        assert any("remains enabled" in w for w in result["warnings"])

        other = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="disabled"
        )
        assert "warnings" not in other
        assert tool_config()["tools"] == {
            tool: "disabled",
            "ha_write_file": "disabled",
        }

    @pytest.mark.parametrize(
        ("tool", "state"),
        [
            ("ha_write_file", "disabled"),
            ("ha_write_file", "pinned"),
            ("ha_config_get_automation", "enabled"),
        ],
    )
    async def test_only_a_changed_state_needs_a_restart(
        self, served: DevTools, tool: str, state: Any
    ) -> None:
        """ha_config_get_automation is pinned by default, so enabling it unpins it."""
        answers = [
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool=tool, state=state
            )
            for _ in range(2)
        ]
        assert [a["data"]["restart_required"] for a in answers] == [True, False]

    async def test_enabling_a_tool_that_is_on_needs_no_restart(
        self, served: DevTools
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="enabled"
        )
        assert result["data"]["restart_required"] is False

    async def test_an_exposure_change_keeps_the_states_and_needs_no_restart(
        self, served: DevTools
    ) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="disabled", llm_api=False
        )
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_search", llm_api=True
        )
        assert result["data"]["restart_required"] is False
        assert tool_config()["tools"] == {"ha_write_file": "disabled"}
        assert tool_config()["llm_api"] == {"ha_write_file": False, "ha_search": True}

    async def test_llm_api_exposure_says_it_needs_the_embedded_server(
        self, served: DevTools
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_search", llm_api=False
        )
        assert result["data"]["llm_api"] is False
        assert tool_config()["llm_api"]["ha_search"] is False
        assert any("embedded" in w for w in result["warnings"])

    async def test_the_tool_is_required(self, served: DevTools) -> None:
        with pytest.raises(ToolError, match="'tool' is required"):
            await served.ha_dev_manage_mcp_server(action="set_tool", state="disabled")

    async def test_something_to_change_is_required(self, served: DevTools) -> None:
        with pytest.raises(ToolError, match="at least one"):
            await served.ha_dev_manage_mcp_server(action="set_tool", tool="ha_search")

    async def test_a_state_given_as_value_changes_nothing(
        self, served: DevTools
    ) -> None:
        """It used to save only the exposure and report success."""
        with pytest.raises(ToolError, match="'value' does not apply"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_search", llm_api=True, value="disabled"
            )
        assert tool_config() == {}

    async def test_a_wildcard_is_not_a_tool(self, served: DevTools) -> None:
        """Gating '*' would gate every tool, the developer recovery actions too."""
        with pytest.raises(ToolError, match="wildcard"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="*", gated=True
            )

    async def test_a_misspelt_tool_is_refused_before_anything_is_saved(
        self, served: DevTools
    ) -> None:
        """A typo'd gate used to save a rule for no tool and report success
        while the intended tool stayed ungated (Codex #1993 round 3)."""
        with pytest.raises(ToolError, match="Unknown tool"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_call_servce", state="disabled"
            )
        assert tool_config() == {}

    async def test_a_misspelt_tool_is_refused_beside_an_unusable_tool_config(
        self, served: DevTools
    ) -> None:
        """The names come from the registry, not through that file."""
        (get_data_dir() / "tool_config.json").write_text('{"tools": []}')
        with pytest.raises(ToolError, match="Unknown tool"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_call_servce", state="disabled"
            )

    async def test_a_tool_behind_an_off_feature_flag_can_still_be_set(
        self, served: DevTools
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_write_file", state="pinned"
        )
        assert result["data"]["state"] == "pinned"


@pytest.mark.usefixtures("_policy_access_on")
class TestSecurityGate:
    """``gated`` adds or removes the tool's unconditional policy rule."""

    async def test_gating_adds_a_bare_rule_and_says_policies_are_off(
        self, served: DevTools
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        assert result["data"]["gated"] is True
        assert result["data"]["policy_rules_changed"] is True
        assert [(r.tool_name, r.when) for r in policy_rules()] == [
            ("ha_call_service", [])
        ]
        assert any("enable_tool_security_policies" in w for w in result["warnings"])
        assert result["data"]["restart_required"] is False
        assert tool_config() == {}

    async def test_ungating_removes_the_rule(self, served: DevTools) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=False
        )
        assert result["data"]["policy_rules_changed"] is True
        assert policy_rules() == []

    async def test_gating_twice_adds_one_rule(self, served: DevTools) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        assert result["data"]["policy_rules_changed"] is False
        assert len(policy_rules()) == 1

    async def test_a_conditional_rule_survives_gating_and_ungating(
        self, served: DevTools
    ) -> None:
        """Only the bare gate is the toggle's to add and remove (Codex #1993 P1)."""
        conditional = Rule(
            tool_name="ha_call_service",
            when=[Predicate(path="args.domain", op="eq", value="lock")],
        )
        _store_policy(conditional)
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        assert sorted(bool(r.when) for r in policy_rules()) == [False, True]

        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=False
        )
        assert [r.when for r in policy_rules()] == [conditional.when]

    async def test_a_new_gate_goes_before_a_wildcard_rule(
        self, served: DevTools
    ) -> None:
        """The first matching rule wins, as in the web UI: a gate after '*'
        would take the wildcard's remember window."""
        _store_policy(Rule(tool_name="*", remember_minutes=60))
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", gated=True
        )
        assert [r.tool_name for r in policy_rules()] == ["ha_call_service", "*"]

    async def test_a_gate_under_a_gate_everything_rule_can_be_removed(
        self, served: DevTools
    ) -> None:
        """The tool's own rule carries its own remember window, so adding and
        removing it are real changes even though '*' gates it anyway."""
        _store_policy(Rule(tool_name="*", remember_minutes=60))
        for gated in (True, False):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_call_service", gated=gated
            )
        assert [r.tool_name for r in policy_rules()] == ["*"]

    async def test_a_refused_state_change_saves_no_gate(self, served: DevTools) -> None:
        """Every field is checked before anything is written."""
        with pytest.raises(ToolError, match="strict best-practices"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool",
                tool="ha_get_skill_guide",
                state="disabled",
                gated=True,
            )
        assert policy_rules() == []

    async def test_a_refused_gate_saves_no_state(self, served: DevTools) -> None:
        (get_data_dir() / "tool_policy.json").write_text("{not json")
        with pytest.raises(ToolError, match="json is invalid"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_write_file", state="disabled", gated=True
            )
        assert tool_config() == {}

    async def test_a_failed_gate_write_says_the_state_was_already_saved(
        self, served: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def disk_full(*_args: object, **_kwargs: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(persistence, "save_policy", disk_full)
        with pytest.raises(ToolError, match="already saved"):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_history", state="pinned", gated=True
            )
        assert tool_config()["tools"]["ha_get_history"] == "pinned"

        with pytest.raises(ToolError, match="disk full") as gate_only:
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_history", gated=True
            )
        assert "already saved" not in str(gate_only.value)


@pytest.mark.usefixtures("_policy_access_on")
class TestSecurityGateUnderAllowList:
    """In an allow list the bare rule approves its tool (issue #2540)."""

    @pytest.fixture(autouse=True)
    def _allow_list(self) -> None:
        _store_policy(Rule(tool_name="ha_get_state"), rule_effect="allow")

    async def test_gating_removes_the_approval(self, served: DevTools) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_get_state", gated=True
        )
        assert result["data"]["policy_rules_changed"] is True
        assert policy_rules() == []

    async def test_ungating_adds_an_approval(self, served: DevTools) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_search", gated=False
        )
        assert sorted(r.tool_name for r in policy_rules()) == [
            "ha_get_state",
            "ha_search",
        ]

    async def test_gating_under_an_approve_everything_rule_is_refused(
        self, served: DevTools
    ) -> None:
        _store_policy(
            Rule(tool_name="ha_get_state"), Rule(tool_name="*"), rule_effect="allow"
        )
        with pytest.raises(
            ToolError, match="unconditional '\\*' rule in this allow list approves"
        ):
            await served.ha_dev_manage_mcp_server(
                action="set_tool", tool="ha_get_state", gated=True
            )
        assert [r.tool_name for r in policy_rules()] == ["ha_get_state", "*"]

    async def test_list_shows_unapproved_tools_as_gated(self, served: DevTools) -> None:
        gated = (await _listed(served))["gated"]
        assert gated["ha_get_state"] is False
        assert gated["ha_call_service"] is True

    async def test_list_shows_nothing_gated_under_an_approve_everything_rule(
        self, served: DevTools
    ) -> None:
        _store_policy(Rule(tool_name="*"), rule_effect="allow")
        assert not any((await _listed(served))["gated"].values())


async def _listed(dev_tools: DevTools) -> dict[str, Any]:
    data: dict[str, Any] = (
        await dev_tools.ha_dev_manage_mcp_server(action="list_tools")
    )["data"]
    return data


class TestListTools:
    @pytest.mark.usefixtures("_policy_access_on")
    async def test_list_shows_state_and_gate(self, served: DevTools) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_call_service", state="disabled", gated=True
        )
        listed = await _listed(served)
        assert listed["states"]["ha_call_service"] == "disabled"
        assert listed["gated"]["ha_call_service"] is True
        assert listed["gated"]["ha_search"] is False
        assert listed["policies_enabled"] is False
        assert "ha_search" in listed["mandatory_tools"]

    async def test_a_corrupt_policy_file_hides_the_gates_with_a_warning(
        self, served: DevTools
    ) -> None:
        """It must not read as a clean policy with nothing gated."""
        (get_data_dir() / "tool_policy.json").write_text("{not json")
        result = await served.ha_dev_manage_mcp_server(action="list_tools")
        assert result["data"]["gated"] is None
        assert any("tool_policy.json is invalid" in w for w in result["warnings"])

    async def test_list_names_the_setting_a_missing_tool_waits_for(
        self, served: DevTools
    ) -> None:
        rows = {row["name"]: row for row in (await _listed(served))["tools"]}
        assert rows["ha_search"].get("disabled_by") is None
        assert rows["ha_write_file"]["disabled_by"] == "enable_filesystem_tools"

    @pytest.mark.parametrize("policies", [True, False])
    async def test_list_says_whether_the_policy_gate_is_running(
        self,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        policies: bool,
    ) -> None:
        """The gate is wired at startup only, whatever the saved flag says now."""
        server = serve(monkeypatch, core_client, policies=policies)
        result = await DevTools(core_client, server=server).ha_dev_manage_mcp_server(
            action="list_tools"
        )
        assert result["data"]["policies_live"] is policies
