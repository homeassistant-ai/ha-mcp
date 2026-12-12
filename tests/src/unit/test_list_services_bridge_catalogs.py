"""ha_list_services lists WebSocket commands and LLM tools through the component.

The tool runs on the server's own client against a real ``hass``: Core's
``config`` integration registers the commands, Core's ``llm`` and ``knx``
integrations the LLM APIs. ``core_client`` is the client without the
component, ``component_core_client`` the same with its commands registered.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.components.knx.llm_api import KNXLLMAPI
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.integration_ws_commands import refuse_ws_command
from ha_mcp.tools.tools_services import ServiceDiscoveryTools
from ha_mcp.tools.util_helpers import raw_ws_refusal

from ._knx_core import set_up_llm_apis


@pytest.fixture
async def config_commands(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "config", {})


@pytest.fixture
async def llm_apis(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    await set_up_llm_apis(hass, monkeypatch)


async def _commands(client: HomeAssistantClient, **params: Any) -> dict[str, Any]:
    result = await ServiceDiscoveryTools(client).ha_list_services(
        catalog="ws_commands", limit=200, **params
    )
    return {row["command"]: row for row in result["ws_commands"]}


@pytest.mark.usefixtures("config_commands")
async def test_a_command_ha_call_service_refuses_is_listed_with_its_refusal(
    component_core_client: HomeAssistantClient,
) -> None:
    rows = await _commands(component_core_client, domain="config")

    # ha_call_service refuses registry deletes: ha_remove_* wraps them.
    assert rows["config/area_registry/delete"]["dispatchable"] is False
    refusal = raw_ws_refusal("config/area_registry/delete")
    assert refusal is not None
    assert rows["config/area_registry/delete"]["refusal"] == refusal.as_text()
    assert rows["config/area_registry/list"]["dispatchable"] is True
    assert "refusal" not in rows["config/area_registry/list"]


@pytest.mark.usefixtures("config_commands")
async def test_a_service_invoking_command_is_refused_like_ha_call_service_refuses_it(
    component_core_client: HomeAssistantClient,
) -> None:
    rows = await _commands(component_core_client, query="call_service")

    assert rows["call_service"]["dispatchable"] is False
    with pytest.raises(ToolError) as refused:
        refuse_ws_command("call_service", {})
    # The message alone: the generic suggestions of its error code are left out.
    error = json.loads(str(refused.value))["error"]
    assert rows["call_service"]["refusal"] == error["message"]


@pytest.mark.usefixtures("config_commands")
async def test_pages_walk_every_registered_command_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    tools = ServiceDiscoveryTools(component_core_client)
    registered = sorted(hass.data["websocket_api"])
    listed: list[dict[str, Any]] = []
    offset: int | None = 0
    while offset is not None:
        page = await tools.ha_list_services(
            catalog="ws_commands", limit=40, offset=offset
        )
        assert page["total_count"] == len(registered)
        listed.extend(page["ws_commands"])
        offset = page["next_offset"]

    assert [row["command"] for row in listed] == registered
    # Every command went through ha_call_service's refusals without error.
    assert all(isinstance(row["dispatchable"], bool) for row in listed)
    own = next(row for row in listed if row["command"] == "ha_mcp_tools/info")
    assert own["dispatchable"] is False


@pytest.mark.usefixtures("config_commands")
async def test_query_and_domain_leave_only_matching_commands(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    tools = ServiceDiscoveryTools(component_core_client)
    by_query = await tools.ha_list_services(
        catalog="ws_commands", query="AREA_REGISTRY/", limit=200
    )
    by_domain = await tools.ha_list_services(
        catalog="ws_commands", domain="config", limit=200
    )

    matching = [name for name in hass.data["websocket_api"] if "area_registry/" in name]
    assert matching
    assert sorted(row["command"] for row in by_query["ws_commands"]) == sorted(matching)
    assert by_query["total_count"] == len(matching)
    assert all(row["command"].startswith("config/") for row in by_domain["ws_commands"])
    assert by_domain["domains"] == ["config"]


@pytest.mark.usefixtures("config_commands")
async def test_summary_leaves_the_schema_out_and_full_adds_it(
    component_core_client: HomeAssistantClient,
) -> None:
    summary = await _commands(component_core_client, domain="config")
    full = await _commands(component_core_client, domain="config", detail_level="full")

    assert "schema" not in summary["config/area_registry/list"]
    assert full["config/area_registry/list"]["description_complete"] is True
    assert "type" in full["config/area_registry/list"]["schema"]["properties"]


@pytest.mark.usefixtures("config_commands")
async def test_service_fields_projects_the_command_records(
    component_core_client: HomeAssistantClient,
) -> None:
    result = await ServiceDiscoveryTools(component_core_client).ha_list_services(
        catalog="ws_commands", domain="config", service_fields=["command"]
    )

    assert result["ws_commands"]
    assert all(set(row) == {"command"} for row in result["ws_commands"])


@pytest.mark.usefixtures("llm_apis")
async def test_llm_tools_of_one_integration_are_listed_for_discovery(
    component_core_client: HomeAssistantClient,
) -> None:
    result = await ServiceDiscoveryTools(component_core_client).ha_list_services(
        catalog="llm_tools", domain="knx", limit=200
    )

    tools = {tool["name"]: tool for tool in result["llm_tools"]}
    assert "create_entity" in tools
    assert {(tool["api"], tool["integration"]) for tool in tools.values()} == {
        ("knx", "knx")
    }
    assert "schema" not in tools["create_entity"]
    assert result["domains"] == ["knx"]


@pytest.mark.usefixtures("llm_apis")
async def test_query_leaves_only_llm_tools_that_mention_it(
    component_core_client: HomeAssistantClient,
) -> None:
    tools = ServiceDiscoveryTools(component_core_client)
    every = await tools.ha_list_services(catalog="llm_tools", limit=200)
    found = await tools.ha_list_services(
        catalog="llm_tools", query="Describe_Channel", limit=200
    )

    names = [tool["name"] for tool in found["llm_tools"]]
    assert "describe_channel" in names
    assert len(names) < every["total_count"]
    assert all(
        "describe_channel"
        in f"{tool['name']} {tool['title']} {tool['description']}".lower()
        for tool in found["llm_tools"]
    )


@pytest.mark.usefixtures("llm_apis")
async def test_an_llm_api_that_cannot_be_listed_is_a_warning(
    component_core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(self: KNXLLMAPI, llm_context: llm.LLMContext) -> llm.APIInstance:
        raise HomeAssistantError("KNX project not loaded")

    monkeypatch.setattr(KNXLLMAPI, "async_get_api_instance", refuse)

    result = await ServiceDiscoveryTools(component_core_client).ha_list_services(
        catalog="llm_tools"
    )

    assert result["llm_tools"]
    assert any(
        "knx" in warning and "KNX project not loaded" in warning
        for warning in result["warnings"]
    )


@pytest.mark.parametrize("catalog", ["ws_commands", "llm_tools"])
async def test_without_the_component_the_catalog_says_it_needs_the_component(
    core_client: HomeAssistantClient, catalog: str
) -> None:
    with pytest.raises(ToolError) as raised:
        await ServiceDiscoveryTools(core_client).ha_list_services(catalog=catalog)

    error = json.loads(str(raised.value))["error"]
    assert error["code"] == "COMPONENT_NOT_INSTALLED"
    assert "ha_mcp_tools component" in error["message"]
