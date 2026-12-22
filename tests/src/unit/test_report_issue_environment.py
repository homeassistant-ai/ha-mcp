"""What ha_report_issue states about the install it runs on.

Each report comes from ``ha_report_issue`` on the server's own client against a
real Core; the environment block is what triage reads first, so every line
must come from the install itself and a failed probe must stay visible.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.exceptions import ConfigEntryError
from homeassistant.loader import IntegrationNotFound
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components import ha_mcp_tools
from custom_components.ha_mcp_tools.const import DOMAIN
from ha_mcp import __version__
from ha_mcp._vendor import websockets as vendored_websockets
from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.tools import server_version, tools_bug_report
from ha_mcp.tools.bug_report_config import collect_config_toggles
from ha_mcp.utils.data_paths import get_data_dir

from ._bug_report_core import url_body
from ._command_faults import registry_lookup_failing
from ._core_setup import set_up_tools_entry
from ._policy_load_failure import rules_fail_to_load
from ._real_server import build_server
from ._report_issue import report_issue, report_line, set_up_system_health
from ._server_entry import add_server_entry, replace_server
from ._server_entry import set_up as set_up_entry
from ._tools_addons_core import Supervisor
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app


async def test_a_healthy_install_is_described_from_core_and_the_process(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    sent: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Container install without a Supervisor: the lines come from Core's
    config, states and System information and from the running server, and no
    Supervisor is asked (that would log two ERROR lines per report)."""
    monkeypatch.setattr(server_version, "get_version", lambda: __version__)
    await hass.config.async_update(
        location_name="Test Home", time_zone="America/New_York"
    )
    for number in range(3):
        hass.states.async_set(f"light.light_{number}", "on")
    await set_up_system_health(hass)

    report = await report_issue(core_client)

    assert report["diagnostic_info"]["home_assistant_version"] == HA_VERSION
    assert report_line(report, "Home Assistant Version") == HA_VERSION
    assert report_line(report, "Connection Status") == "Connected"
    assert report_line(report, "Entity Count") == str(len(hass.states.async_all()))
    # The report is public; the home's name and whereabouts diagnose nothing.
    for personal in ("Test Home", "America/New_York"):
        assert personal not in str(report)
    assert report_line(report, "ha-mcp Version") == __version__
    assert report_line(report, "Supervisor").startswith("none")
    assert not [
        call
        for call in sent.await_args_list
        if call.args[0]["type"] == "supervisor/api"
    ]
    # The vendor sync strips the compiled extension, so the shipped copy is
    # pure Python; a "throughput dropped" report needs to see that.
    assert report_line(report, "websockets Dependency").startswith(
        f"vendored {vendored_websockets.__version__} (pure-Python) | shared env copy: "
    )
    assert report_line(report, "Tool Policy").startswith("0 rules")
    assert "=== ha-mcp Config Toggles ===" in report["formatted_report"]
    instance = report["diagnostic_info"]["instance"]
    assert instance["instance_id"]
    assert instance["uptime_seconds"] >= 0


async def test_unreachable_home_assistant_keeps_every_failed_probe_visible(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A report is needed most when the install is broken: it must still be
    built, and each failed probe must read as failed, not as absent."""

    def unreadable_metadata() -> str:
        raise RuntimeError("metadata read failed")

    monkeypatch.setattr(server_version, "get_version", unreadable_metadata)
    (get_data_dir() / "tool_policy.json").write_text("{not json", encoding="utf-8")

    with (
        patch.object(
            core_client,
            "get_config",
            AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
        ),
        patch.object(
            core_client,
            "get_states",
            AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
        ),
        patch.object(
            core_client,
            "send_websocket_message",
            AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
        ),
    ):
        report = await report_issue(core_client)

    assert report["success"] is True
    assert report_line(report, "Connection Status").startswith("Connection Error")
    assert report_line(report, "Home Assistant Version") == "Unknown"
    assert report_line(report, "Entity Count") == "Unknown"
    for label, command in (
        ("Custom Component", "manifest/get"),
        ("File & YAML Tools entry", "config_entries/get"),
        ("In-process Server entry", "config_entries/get"),
        ("Component repairs", "config_entries/get"),
    ):
        assert report_line(report, label) == (
            f"unknown ({command}: HomeAssistantConnectionError)"
        )
    for label in ("Home Assistant Install", "Supervisor"):
        assert report_line(report, label).startswith("unknown (system_health/info")
    assert "could not be verified" in report_line(report, "ha-mcp Version")
    assert report_line(report, "Tool Policy") == (
        "unreadable (invalid JSON), switched off"
    )


async def test_unanswered_state_read_keeps_the_rest_of_the_install(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    hass.states.async_set("light.kitchen", "on")

    with patch.object(
        core_client,
        "get_states",
        AsyncMock(side_effect=HomeAssistantConnectionError("connection lost")),
    ):
        report = await report_issue(core_client)

    assert report_line(report, "Connection Status") == "Connected"
    assert report_line(report, "Home Assistant Version") == HA_VERSION
    assert report_line(report, "Entity Count") == "Unknown"


async def test_a_policy_that_fails_its_schema_is_reported_as_that(
    core_client: HomeAssistantClient,
) -> None:
    (get_data_dir() / "tool_policy.json").write_text('{"rules": 5}', encoding="utf-8")

    report = await report_issue(core_client)

    assert report_line(report, "Tool Policy") == (
        "unreadable (schema validation failed), switched off"
    )


async def test_the_report_says_whether_the_policy_is_in_force(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch reads True in the report's toggles even where the policies
    failed to load and the user's rules are not in use."""

    async def policy_line(server: HomeAssistantSmartMCPServer, switch: str) -> str:
        monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", switch)
        reset_global_settings()
        async with Client(server.mcp) as client:
            call = asyncio.create_task(client.call_tool("ha_report_issue", {}))
            while not call.done():  # in failsafe mode this call needs approval too
                for pending in server.approval_queue.list_pending():
                    server.approval_queue.approve(pending.token)
                await asyncio.sleep(0.01)
            result = await call
        assert isinstance(result.structured_content, dict)
        return report_line(result.structured_content, "Tool Policy")

    server = build_server(monkeypatch, core_client)
    assert (await policy_line(server, "false")).endswith(", switched off")
    assert (await policy_line(server, "true")).endswith(", active")

    rules_fail_to_load(monkeypatch)
    broken = build_server(monkeypatch, core_client)
    failed = (await policy_line(broken, "true"), await policy_line(broken, "false"))
    assert failed[0].endswith(", failsafe mode (failed to load)")
    assert failed[1].endswith(", switched off (failed to load)")


def test_toggles_carry_the_beta_flags_and_count_the_tool_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A "missing tool" report (#1804) needs the beta master and the gated
    tool families, a flag that is off included; the tool lists are counted,
    not copied."""
    settings = get_global_settings()
    for name, value in {
        "enable_beta_features": True,
        "enable_filesystem_tools": False,
        "disabled_tools": "ha_foo,ha_bar",
        "pinned_tools": "",
    }.items():
        monkeypatch.setattr(settings, name, value)

    toggles = collect_config_toggles(settings)

    assert toggles["enable_beta_features"] is True
    assert toggles["enable_filesystem_tools"] is False
    assert toggles["disabled_tools_count"] == 2
    assert toggles["pinned_tools_count"] == 0


async def _tools_absent_server_added(hass: HomeAssistant) -> None:
    assert await set_up_entry(hass, add_server_entry(hass))


async def _tools_set_up_server_not_added(hass: HomeAssistant) -> None:
    await set_up_tools_entry(hass)
    # An unloaded legacy entry without an entry_type marker counts as a tools
    # entry, not a server entry.
    MockConfigEntry(domain=DOMAIN, title="HA MCP Tools").add_to_hass(hass)


async def _renamed_server_entry(hass: HomeAssistant) -> None:
    entry = add_server_entry(hass)
    hass.config_entries.async_update_entry(entry, title="My Renamed Entry")
    assert await set_up_entry(hass, entry)


@pytest.mark.parametrize(
    ("set_up", "tools_line", "server_line"),
    [
        pytest.param(
            _tools_absent_server_added,
            "not added",
            "added (entry_type=server, state=loaded)",
            id="tools-entry-never-added",
        ),
        pytest.param(
            _tools_set_up_server_not_added,
            "added (entry_type=tools, state=loaded); "
            "added (entry_type=tools, state=not_loaded)",
            "not added",
            id="server-entry-not-added",
        ),
        # The user can rename an entry; only the component knows its type.
        pytest.param(
            _renamed_server_entry,
            "not added",
            "added (entry_type=server, state=loaded)",
            id="renamed-server-entry",
        ),
    ],
)
async def test_both_component_entries_are_named_next_to_each_other(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    set_up: Callable[[HomeAssistant], Awaitable[None]],
    tools_line: str,
    server_line: str,
) -> None:
    """Integration installed but the File & YAML entry never added (#1996),
    or an add-on install that also added the server entry, must each be
    readable from the report next to Installation Method."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "diagnostics", {})
    replace_server(monkeypatch)
    await set_up(hass)

    report = await report_issue(core_client)

    assert report_line(report, "File & YAML Tools entry") == tools_line
    assert report_line(report, "In-process Server entry").startswith(server_line)
    assert report_line(report, "Component repairs") == "none"
    assert f"- **In-process Server entry:** {server_line}" in report["issue_body"]


async def _failed_server_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A server entry Core failed to set up, with a reason naming the
    instance's own internal URL host."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "network", {})
    await async_process_ha_core_config(
        hass, {"internal_url": "http://nas.example:8123"}
    )
    refuse = AsyncMock(side_effect=ConfigEntryError("no answer from nas.example:8123"))
    monkeypatch.setattr(ha_mcp_tools, "async_setup_entry", refuse)
    assert not await set_up_entry(hass, add_server_entry(hass))


async def test_a_failure_reason_loses_this_instances_own_host(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core's reason for a failed setup is what a maintainer asks for first.
    It often echoes the URL it could not reach, and the issue body is public,
    so the instance's own host is redacted from it."""
    assert await async_setup_component(hass, "diagnostics", {})
    await _failed_server_entry(hass, monkeypatch)

    report = await report_issue(core_client)

    assert report_line(report, "In-process Server entry").startswith(
        "added (entry_type=server, state=setup_error, "
        "reason=no answer from [HA_HOST]:8123)"
    )


async def test_without_entries_the_server_entry_is_not_added(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The common install: Core runs ``config``, the component has no entry."""
    assert await async_setup_component(hass, "config", {})

    report = await report_issue(core_client)

    assert report_line(report, "In-process Server entry") == "not added"
    assert report_line(report, "Component repairs") == "none"


async def test_an_unserved_diagnostics_download_lists_cores_rows(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the download the entry types are unknown: Core's rows are
    listed unclassified, with their state and reason. Core's raw reason loses
    the instance's own host there too."""
    await _failed_server_entry(hass, monkeypatch)

    report = await report_issue(core_client)

    line = report_line(report, "File & YAML Tools entry")
    assert "title=HA-MCP Server" in line
    assert "state=setup_error" in line
    assert "reason=no answer from [HA_HOST]:8123" in line
    assert "entries above" in report_line(report, "In-process Server entry")
    assert report_line(report, "Component repairs") == "unknown (diagnostics: HTTP 404)"


async def test_unserved_entry_rows_leave_the_link_to_the_users_text(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The link is cut to fit, and the user's description is what gives way to
    a long environment block. Here both entries are disabled, so Core serves
    no file for them."""
    assert await async_setup_component(hass, "config", {})
    for title in ("HA-MCP Server", "HA MCP Tools"):
        entry = MockConfigEntry(
            domain=DOMAIN, title=title, disabled_by=ConfigEntryDisabler.USER
        )
        entry.add_to_hass(hass)
    description = "The light does not turn on. " * 40

    report = await report_issue(core_client, description=description)

    line = report_line(report, "File & YAML Tools entry")
    assert "title=HA-MCP Server" in line
    assert "title=HA MCP Tools" in line
    assert "disabled_by=user" in line
    assert description.strip() in url_body(report["issue_url"])


async def test_a_component_core_does_not_find_is_reported_in_cores_words(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core gives the same answer for a missing folder and a broken manifest, so
    "not installed" would be wrong for the second. Any other refusal is no
    version either."""
    missing = IntegrationNotFound(DOMAIN)
    with patch(
        "homeassistant.components.websocket_api.commands.async_get_integration",
        AsyncMock(side_effect=missing),
    ):
        report = await report_issue(core_client)

    assert report_line(report, "Custom Component") == "Integration not found"

    with registry_lookup_failing(hass, "manifest/get"):
        report = await report_issue(core_client)

    assert report_line(report, "Custom Component") == (
        "unknown (manifest/get: home_assistant_error)"
    )


async def test_entries_core_does_not_serve_read_unknown(
    core_client: HomeAssistantClient,
) -> None:
    """Without ``config`` Core rejects ``config_entries/get``: "not added"
    would be a claim nobody checked."""
    report = await report_issue(core_client)

    assert report["success"] is True
    for label in (
        "File & YAML Tools entry",
        "In-process Server entry",
        "Component repairs",
    ):
        assert report_line(report, label).startswith("unknown")


async def test_supervised_install_reports_cores_supervisor_block(
    hass: HomeAssistant,
    core_supervisor: Supervisor,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """App tool failures depend on the Supervisor release (#2270, #2278), and
    a degraded one explains them: the line carries what Core's System
    information shows for it, without asking Supervisor. The embedded server
    must not read as the add-on or as plain Docker: the Core container carries
    both ``SUPERVISOR_TOKEN`` and ``/.dockerenv``."""
    await set_up_system_health(hass)
    monkeypatch.setenv("HA_MCP_EMBEDDED", "1")
    monkeypatch.setenv("SUPERVISOR_TOKEN", "core-supervisor-token")

    report = await report_issue(core_client)

    line = report_line(report, "Supervisor")
    for fact in (
        "host_os=Home Assistant OS 16.3",
        "supervisor_version=supervisor-2026.11.0",
        "healthy=true",
        "supported=true",
    ):
        assert fact in line
    for personal in ("nameservers", "installed_addons"):
        assert personal not in line
    assert f"- **Supervisor:** {line}\n" in report["issue_body"]
    assert ("GET", "/info") not in core_supervisor.requests
    assert report_line(report, "Installation Method") == "embedded"


async def test_http_report_skips_parent_process_detection(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a stdio server has its host app as the parent process: walking
    the tree over HTTP would name an unrelated process."""
    for name in ("FASTMCP_TRANSPORT", "MCP_HTTP_PORT", "FASTMCP_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("FASTMCP_TRANSPORT", "http")
    monkeypatch.setattr(sys, "argv", ["/usr/bin/ha-mcp"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    walks: list[None] = []

    def walk() -> dict[str, str]:
        walks.append(None)
        return {}

    monkeypatch.setattr(tools_bug_report, "detect_client_host", walk)

    report = await report_issue(core_client)

    assert report_line(report, "MCP Transport") == "http"
    assert not walks
