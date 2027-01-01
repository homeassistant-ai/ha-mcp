"""ha_list_services lists WebSocket commands and LLM tools through the component.

The tool runs on the server's own client against a real ``hass``: Core's
``config`` and ``backup`` integrations register the commands, Core's ``llm``
and ``homeassistant`` integrations and a made-up one (``_llm_api_helpers``) the
LLM APIs. ``core_client`` is the client without the component,
``component_core_client`` the same with its commands registered.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.read_only import read_only_request
from ha_mcp.tools.tools_service import ServiceTools
from ha_mcp.tools.tools_services import ServiceDiscoveryTools

from ._llm_api_helpers import (
    LooseTool,
    relayed_users_tool,
    set_up_core_apis,
    set_up_made_up_api,
)
from ._tool_errors import error_of


@pytest.fixture
async def config_commands(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "config", {})


async def _list(client: HomeAssistantClient, **params: Any) -> dict[str, Any]:
    result: dict[str, Any] = await ServiceDiscoveryTools(client).ha_list_services(
        **{"catalog": "ws_commands", "limit": 200, **params}
    )
    return result


@pytest.mark.usefixtures("config_commands")
@pytest.mark.parametrize("snapshots", [True, False])
async def test_a_command_is_dispatchable_exactly_when_ha_call_service_sends_it(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    sent: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    snapshots: bool,
) -> None:
    """Each listed command is sent with a field no command has, so Core refuses
    the ones that reach it and none runs."""
    assert await async_setup_component(hass, "backup", {})
    settings = get_global_settings()
    monkeypatch.setattr(settings, "enable_snapshot_actions", snapshots)
    monkeypatch.setattr(settings, "backup_read_only", False)
    rows = (await _list(component_core_client))["services"]
    assert len(rows) == len(hass.data["websocket_api"])
    tools = ServiceTools(component_core_client)

    for command, row in rows.items():
        sent.reset_mock()
        with pytest.raises(ToolError) as raised:
            await tools.ha_call_service(ws_command=command, data={"no_such_field": 1})
        assert row["dispatchable"] is bool(sent.await_count), command
        if not row["dispatchable"]:
            assert row["refusal"].startswith(error_of(raised)["message"])

    assert rows["backup/generate"]["dispatchable"] is snapshots
    assert rows["backup/delete"]["dispatchable"] is False


@pytest.mark.usefixtures("config_commands")
@pytest.mark.parametrize(
    ("command", "tool"),
    [
        ("config/area_registry/delete", "ha_remove_area_or_floor"),
        ("config/area_registry/update", "ha_set_area_or_floor"),
    ],
)
async def test_a_refusal_names_the_commands_own_tool(
    component_core_client: HomeAssistantClient, command: str, tool: str
) -> None:
    rows = (await _list(component_core_client, query=command))["services"]

    assert tool in rows[command]["refusal"]


@pytest.mark.usefixtures("config_commands")
async def test_a_refusal_leaves_out_the_suggestions_every_error_of_its_code_has(
    component_core_client: HomeAssistantClient,
) -> None:
    rows = (await _list(component_core_client, query="call_service"))["services"]

    with pytest.raises(ToolError) as raised:
        await ServiceTools(component_core_client).ha_call_service(
            ws_command="call_service"
        )
    assert rows["call_service"]["refusal"] == error_of(raised)["message"]


@pytest.mark.usefixtures("config_commands")
async def test_read_only_mode_says_that_no_command_can_be_sent(
    component_core_client: HomeAssistantClient,
) -> None:
    with read_only_request():
        blocked = await _list(component_core_client)
    usual = await _list(component_core_client)

    (warning,) = blocked["warnings"]
    assert "Read Only Mode" in warning
    assert "warnings" not in usual


@pytest.mark.usefixtures("config_commands")
async def test_every_catalog_answers_in_the_same_shape(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_apis(hass)

    answers = [
        await _list(component_core_client, catalog=catalog)
        for catalog in ("services", "ws_commands", "llm_tools")
    ]

    assert all(isinstance(answer["services"], dict) for answer in answers)
    assert all(answer["services"] for answer in answers)
    assert len({frozenset(answer) for answer in answers}) == 1


@pytest.mark.usefixtures("config_commands")
async def test_pages_walk_every_registered_command_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    registered = sorted(hass.data["websocket_api"])
    listed: list[str] = []
    offset: int | None = 0
    while offset is not None:
        page = await _list(component_core_client, limit=40, offset=offset)
        assert page["total_count"] == len(registered)
        assert len(page["services"]) <= 40
        listed.extend(page["services"])
        offset = page["next_offset"]

    assert listed == registered


@pytest.mark.usefixtures("config_commands")
async def test_query_and_domain_leave_only_matching_commands(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    by_query = await _list(component_core_client, query="AREA_REGISTRY/")
    by_domain = await _list(component_core_client, domain="config")

    matching = {name for name in hass.data["websocket_api"] if "area_registry/" in name}
    assert matching
    assert by_query["services"].keys() == matching
    assert by_query["total_count"] == len(matching)
    assert all(command.startswith("config/") for command in by_domain["services"])
    assert by_domain["domains"] == ["config"]


async def test_a_command_without_a_prefix_has_no_domain(
    component_core_client: HomeAssistantClient,
) -> None:
    result = await _list(component_core_client, query="ping")

    assert result["services"].keys() == {"ping"}
    assert result["domains"] == []


@pytest.mark.usefixtures("config_commands")
async def test_summary_leaves_the_schema_out_and_full_adds_it(
    component_core_client: HomeAssistantClient,
) -> None:
    summary = await _list(component_core_client, domain="config")
    full = await _list(component_core_client, domain="config", detail_level="full")

    assert summary["services"]["config/area_registry/list"].keys() == {
        "command",
        "dispatchable",
    }
    row = full["services"]["config/area_registry/list"]
    assert row["description_complete"] is True
    assert "type" in row["schema"]["properties"]


@pytest.mark.usefixtures("config_commands")
async def test_full_detail_warns_once_of_schemas_core_cannot_describe(
    component_core_client: HomeAssistantClient,
) -> None:
    summary = await _list(component_core_client, domain="config")
    full = await _list(component_core_client, domain="config", detail_level="full")

    # Core validates several of its registry commands with plain functions.
    rows = full["services"].values()
    assert sum(not row["description_complete"] for row in rows) > 1
    assert len(full["warnings"]) == 1
    assert not any("warnings" in row for row in rows)
    assert "warnings" not in summary
    assert not any("undescribed_fields" in r for r in summary["services"].values())
    update = full["services"]["config/core/update"]
    assert {"external_url", "internal_url"} <= set(update["undescribed_fields"])


@pytest.mark.usefixtures("config_commands")
async def test_service_fields_projects_the_command_records(
    component_core_client: HomeAssistantClient,
) -> None:
    result = await _list(
        component_core_client, domain="config", service_fields=["command"]
    )

    assert result["services"]
    assert all(row == {"command": key} for key, row in result["services"].items())


async def test_llm_tools_of_one_integration_are_listed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_apis(hass)
    await set_up_made_up_api(hass)

    result = await _list(component_core_client, catalog="llm_tools", domain="made_up")

    assert result["services"].keys() == {"made_up.sort"}
    tool = result["services"]["made_up.sort"]
    assert (tool["api"], tool["name"]) == ("made_up", "sort")
    assert "schema" not in tool
    assert result["domains"] == ["made_up"]


@pytest.mark.parametrize("query", ["SORT", "ARRANGE", "PANTRY"])
async def test_query_finds_an_llm_tool_by_name_title_or_description(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, query: str
) -> None:
    await set_up_made_up_api(hass)

    found = await _list(component_core_client, catalog="llm_tools", query=query)

    assert found["services"].keys() == {"made_up.sort"}


async def test_an_llm_tool_without_an_integration_is_listed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_made_up_api(hass)

    result = await _list(component_core_client, catalog="llm_tools")

    assert result["services"].keys() == {"made_up.sort", "made_up.count"}
    assert result["domains"] == ["made_up"]


async def test_a_user_tool_is_listed_with_why_it_is_not_called(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_made_up_api(hass, tools=(relayed_users_tool(), LooseTool()))

    rows = (await _list(component_core_client, catalog="llm_tools"))["services"]

    users = rows["made_up.cabin__config__list_users"]
    assert users["dispatchable"] is False
    assert "refused by policy" in users["refusal"]
    assert "refused" not in users
    assert rows["made_up.count"]["dispatchable"] is True


async def test_an_llm_api_that_cannot_be_listed_is_a_warning(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_core_apis(hass)
    await set_up_made_up_api(hass, error=HomeAssistantError("pantry not loaded"))

    result = await _list(component_core_client, catalog="llm_tools")

    assert result["services"]
    (warning,) = result["warnings"]
    assert "made_up" in warning
    assert "pantry not loaded" in warning


@pytest.mark.parametrize("catalog", ["ws_commands", "llm_tools"])
async def test_without_the_component_the_catalog_says_it_needs_the_component(
    core_client: HomeAssistantClient, catalog: str
) -> None:
    with pytest.raises(ToolError) as raised:
        await _list(core_client, catalog=catalog)

    error = json.loads(str(raised.value))["error"]
    assert error["code"] == "COMPONENT_NOT_INSTALLED"
    assert "ha_mcp_tools component" in error["message"]
