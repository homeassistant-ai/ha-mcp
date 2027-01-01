"""ha_call_assist lists, describes and calls the tools of Core's LLM APIs.

The tool runs on the server's own client connected to a real ``hass``. The APIs
are Core's own (``llm`` and ``homeassistant`` set up) and the one a made-up
integration registers (``_llm_api_helpers``); the component's bridges answer on
``component_core_client``. No conversation agent and no ``mcp_server`` entry is
set up in any test.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import DOMAIN
from ha_mcp import strict_bps
from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.read_only import read_only_request
from ha_mcp.tools.tools_call_assist import CallAssistTools, register_call_assist_tools
from ha_mcp.utils.usage_logger import get_recent_logs

from ._client_spies import sent_messages
from ._core_llm_tools import since_2027_1
from ._llm_api_helpers import (
    LooseTool,
    SpoiledTool,
    TippedTool,
    registered_apis,
    relayed_users_tool,
    set_up_core_apis,
    set_up_made_up_api,
)
from ._tool_errors import rejected_call_body


@pytest.fixture
def tool(core_client: HomeAssistantClient) -> CallAssistTools:
    return CallAssistTools(core_client)


@pytest.fixture
async def pantry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core's own APIs and the made-up one, served through the component."""
    await set_up_core_apis(hass)
    await set_up_made_up_api(hass, prompt="Sort before you count.")


@pytest.mark.usefixtures("pantry")
async def test_the_whole_listing_names_the_llm_apis(tool: CallAssistTools) -> None:
    with read_only_request():
        listing = await tool.ha_call_assist()

    assert "tools" in listing
    assert listing["llm_apis"]["made_up"] == "Made up"
    assert {"assist", "homeassistant"} <= listing["llm_apis"].keys()
    assert "warnings" not in listing


@pytest.mark.usefixtures("pantry")
async def test_an_api_comes_with_its_instructions_and_its_tools_by_title(
    tool: CallAssistTools,
) -> None:
    """Every tool's description and schema at once filled the caller's context."""
    described = await tool.ha_call_assist(llm_api="made_up")

    assert described["llm_api"] == {
        "id": "made_up",
        "name": "Made up",
        "api_prompt": "Sort before you count.",
        "tools": {"sort": "Arrange", "count": "Tally"},
    }


@pytest.mark.usefixtures("pantry")
async def test_a_tool_without_data_is_described_not_called(
    tool: CallAssistTools,
) -> None:
    described = await tool.ha_call_assist(llm_api="made_up", tool="count")

    (row,) = described["llm_api"]["tools"]
    assert row["annotations"]["read_only"] is True
    assert row["schema"]["properties"]["limit"]
    assert "result" not in described


@pytest.mark.usefixtures("pantry")
async def test_a_tool_is_called_as_the_servers_user_and_answers_whole(
    tool: CallAssistTools, hass_admin_user: Any
) -> None:
    called = await tool.ha_call_assist(
        llm_api="made_up", tool="sort", data={"shelves": ["top"]}
    )

    assert called == {
        "success": True,
        "llm_api": "made_up",
        "tool": "sort",
        "result": {"sorted": {"shelves": ["top"]}, "user_id": hass_admin_user.id},
    }


@pytest.mark.usefixtures("pantry")
async def test_a_tool_without_parameters_is_called_with_empty_data(
    tool: CallAssistTools,
) -> None:
    called = await tool.ha_call_assist(llm_api="made_up", tool="count", data={})

    assert called["result"]["sorted"] == {}


@pytest.mark.usefixtures("pantry")
async def test_a_tool_of_cores_own_api_runs_without_an_agent_or_mcp_server(
    tool: CallAssistTools,
) -> None:
    called = await tool.ha_call_assist(
        llm_api="homeassistant",
        tool="homeassistant__render_template",
        data={"template": "{{ 6 * 7 }}"},
    )

    assert "42" in str(called["result"])


@pytest.mark.parametrize(
    ("tools", "name", "said"),
    [
        ((SpoiledTool(),), "taste", "the jam went off"),
        ((TippedTool(),), "stack", "the shelf tipped over"),
    ],
    ids=["error_result", "raised"],
)
async def test_a_tool_that_fails_is_an_error_with_what_it_said(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tool: CallAssistTools,
    tools: tuple[Any, ...],
    name: str,
    said: str,
) -> None:
    """A failed tool read as a success, or as a failure of the component."""
    await set_up_made_up_api(hass, tools=tools)

    body = await rejected_call_body(
        tool.ha_call_assist(llm_api="made_up", tool=name, data={})
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["error"]["message"] == said


@pytest.mark.usefixtures("pantry")
@pytest.mark.parametrize("data", [None, {}], ids=["described", "called"])
async def test_cores_refusal_of_an_unknown_tool_reaches_the_caller(
    tool: CallAssistTools, data: dict[str, Any] | None
) -> None:
    """An empty description read as a tool without parameters."""
    body = await rejected_call_body(
        tool.ha_call_assist(llm_api="made_up", tool="bake", data=data)
    )

    assert 'Tool "bake" not found' in body["error"]["message"]
    assert "ha_call_assist(llm_api='made_up')" in str(body["error"])


@pytest.mark.usefixtures("pantry")
async def test_an_api_core_does_not_know_is_cores_refusal(
    tool: CallAssistTools,
) -> None:
    body = await rejected_call_body(tool.ha_call_assist(llm_api="larder"))

    assert "API larder not found" in body["error"]["message"]
    assert "ha_call_assist()" in str(body["error"])


@pytest.mark.usefixtures("pantry")
@pytest.mark.parametrize("call", [{}, {"tool": "ha_search", "data": {}}])
async def test_ha_mcps_own_api_is_neither_described_nor_called(
    hass: HomeAssistant, tool: CallAssistTools, call: dict[str, Any]
) -> None:
    """Its tools are this server's own: a call through it would come back here."""
    entry = MockConfigEntry(domain=DOMAIN, title="HA-MCP Server")
    entry.add_to_hass(hass)
    await llm_api.async_register_llm_api(
        hass, entry, port=9584, secret_path="/private_x"
    )
    own = next(api_id for api_id in registered_apis(hass) if api_id.startswith(DOMAIN))

    body = await rejected_call_body(tool.ha_call_assist(llm_api=own, **call))

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "ha-mcp's own" in body["error"]["message"]


@pytest.mark.usefixtures("pantry")
async def test_read_only_mode_calls_only_what_core_annotates_as_read_only(
    tool: CallAssistTools,
) -> None:
    """The middleware cannot tell a read from a write by the tool's name."""
    with read_only_request():
        read = await tool.ha_call_assist(llm_api="made_up", tool="count", data={})
        body = await rejected_call_body(
            tool.ha_call_assist(llm_api="made_up", tool="sort", data={})
        )

    assert read["success"] is True
    assert body["error"]["code"] == "READ_ONLY_MODE"
    assert body["blocked_operation"].startswith("llm_api='made_up', tool='sort'")


@pytest.mark.parametrize("call", [{}, {"tool": "sort"}, {"tool": "sort", "data": {}}])
async def test_without_the_component_every_llm_call_says_it_needs_it(
    hass: HomeAssistant, tool: CallAssistTools, call: dict[str, Any]
) -> None:
    """Core serves no command for it, so there is no other route."""
    await set_up_made_up_api(hass)

    body = await rejected_call_body(tool.ha_call_assist(llm_api="made_up", **call))

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert "ha_mcp_tools component" in body["error"]["message"]


@pytest.mark.usefixtures("pantry")
async def test_a_tool_that_calls_actions_cannot_run_ha_mcps_own(
    tool: CallAssistTools, component_core_client: HomeAssistantClient
) -> None:
    """Core's action tool returned the File & YAML caller token, which
    ha_call_service and run_sequence refuse to fetch."""
    with sent_messages(component_core_client) as spy:
        body = await rejected_call_body(
            tool.ha_call_assist(
                llm_api="homeassistant",
                tool="homeassistant__call_action",
                data={"action": "ha_mcp_tools.get_caller_token"},
            )
        )

    assert "ha_mcp_tools.get_caller_token" in body["error"]["message"]
    spy.assert_not_awaited()


@pytest.mark.parametrize(
    ("control", "value"),
    [("enable_snapshot_actions", False), ("backup_read_only", True)],
)
@pytest.mark.parametrize(
    "action", ["backup.create", "hassio.restore_full", "HASSIO.Restore_Full"]
)
@pytest.mark.usefixtures("pantry")
async def test_a_tool_that_calls_actions_is_held_to_the_backup_controls(
    tool: CallAssistTools,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
    value: bool,
    action: str,
) -> None:
    """Core's action tool ran a backup or a restore that the person's backup
    settings make ha_call_service and run_sequence refuse."""
    settings = get_global_settings()
    monkeypatch.setattr(settings, "enable_snapshot_actions", True)
    monkeypatch.setattr(settings, "backup_read_only", False)
    monkeypatch.setattr(settings, control, value)

    with sent_messages(component_core_client) as spy:
        body = await rejected_call_body(
            tool.ha_call_assist(
                llm_api="homeassistant",
                tool="homeassistant__call_action",
                data={"action": action},
            )
        )

    assert control in body["error"]["message"]
    spy.assert_not_awaited()


@since_2027_1
@pytest.mark.parametrize(
    ("control", "value", "held", "called"),
    [
        (
            "enable_snapshot_actions",
            False,
            ["backup__create_backup", "backup__get_config"],
            [],
        ),
        ("backup_read_only", True, ["backup__create_backup"], ["backup__get_config"]),
    ],
)
@pytest.mark.usefixtures("pantry")
async def test_cores_own_backup_tools_are_held_to_the_backup_controls(
    hass: HomeAssistant,
    tool: CallAssistTools,
    monkeypatch: pytest.MonkeyPatch,
    control: str,
    value: bool,
    held: list[str],
    called: list[str],
) -> None:
    """Core's backup tools name no action, so a backup was started with Backup
    Read Only on, and the backups were read with snapshot actions off."""
    assert await async_setup_component(hass, "backup", {})
    settings = get_global_settings()
    monkeypatch.setattr(settings, "enable_snapshot_actions", True)
    monkeypatch.setattr(settings, "backup_read_only", False)
    monkeypatch.setattr(settings, control, value)

    for name in held:
        body = await rejected_call_body(
            tool.ha_call_assist(llm_api="homeassistant", tool=name, data={})
        )
        assert control in body["error"]["message"]
    for name in called:
        answer = await tool.ha_call_assist(llm_api="homeassistant", tool=name, data={})
        assert answer["success"] is True


@pytest.mark.usefixtures("pantry")
async def test_a_backup_action_named_only_as_data_reaches_the_tool(
    tool: CallAssistTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search for the action, or a payload carrying its name, runs nothing."""
    monkeypatch.setattr(get_global_settings(), "backup_read_only", True)
    arguments = {"query": "backup.create", "data": {"action": "hassio.restore_full"}}

    called = await tool.ha_call_assist(llm_api="made_up", tool="sort", data=arguments)

    assert called["result"]["sorted"] == arguments


@pytest.mark.usefixtures("pantry")
async def test_a_redaction_placeholder_never_reaches_a_tool(
    tool: CallAssistTools, component_core_client: HomeAssistantClient
) -> None:
    """A tool that writes would store the placeholder over the real value."""
    with sent_messages(component_core_client) as spy:
        body = await rejected_call_body(
            tool.ha_call_assist(
                llm_api="made_up", tool="sort", data={"limit": "<redacted>"}
            )
        )

    assert "limit" in body["error"]["message"]
    spy.assert_not_awaited()


@pytest.mark.usefixtures("pantry")
async def test_a_tool_call_is_logged_by_its_names_not_its_arguments(
    tool: CallAssistTools,
) -> None:
    """ha_report_issue publishes the log, and a tool's arguments can hold what a
    user said."""
    await tool.ha_call_assist(llm_api="made_up", tool="sort", data={"shelves": ["top"]})

    assert get_recent_logs(1)[0]["parameters"] == {
        "llm_api": "made_up",
        "tool": "sort",
        "data": ["shelves"],
    }


@pytest.mark.usefixtures("pantry")
async def test_arguments_without_a_tool_are_not_taken_for_a_description(
    tool: CallAssistTools,
) -> None:
    body = await rejected_call_body(tool.ha_call_assist(llm_api="made_up", data={}))

    assert 'Tool "" not found' in body["error"]["message"]


@pytest.mark.usefixtures("pantry")
async def test_a_parameter_the_mode_does_not_use_is_named(
    tool: CallAssistTools,
) -> None:
    called = await tool.ha_call_assist(
        llm_api="made_up", tool="count", data={}, wait=False
    )
    listing = await tool.ha_call_assist(timeout=5)

    assert ["wait" in warning for warning in called["warnings"]] == [True]
    assert ["timeout" in warning for warning in listing["warnings"]] == [True]


@pytest.mark.parametrize("data", [None, {}], ids=["described", "called"])
async def test_a_user_tool_is_refused_as_the_raw_commands_are(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tool: CallAssistTools,
    data: dict[str, Any] | None,
) -> None:
    await set_up_made_up_api(hass, tools=(relayed_users_tool(), LooseTool()))

    body = await rejected_call_body(
        tool.ha_call_assist(
            llm_api="made_up", tool="cabin__config__list_users", data=data
        )
    )
    api = (await tool.ha_call_assist(llm_api="made_up"))["llm_api"]

    assert "refused by policy" in body["error"]["message"]
    assert "Home Assistant UI" in str(body["error"]["suggestions"])
    assert api["tools"] == {"count": "Tally"}


@pytest.mark.parametrize(
    ("call", "gated"),
    [({"tool": "intent__HassTurnOn"}, False), ({"llm_api": "homeassistant"}, True)],
    ids=["device_control", "llm_api"],
)
async def test_only_the_llm_apis_need_the_best_practices_key(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    call: dict[str, Any],
    gated: bool,
) -> None:
    """Core's action tool runs automations; Assist's device control cannot."""
    monkeypatch.setattr(strict_bps, "strict_bps_effective", lambda: True)
    mcp = FastMCP("test")
    mcp.add_middleware(strict_bps.StrictBpsMiddleware())
    register_call_assist_tools(mcp, core_client)

    with pytest.raises(ToolError) as refused:
        await mcp.call_tool("ha_call_assist", call)

    assert ("BPS_ACKNOWLEDGMENT_REQUIRED" in str(refused.value)) is gated
