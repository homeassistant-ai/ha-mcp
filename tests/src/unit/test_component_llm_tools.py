"""The component's llm_tools bridge lists the tools of Core's LLM APIs.

The APIs are the ones Core registers once its ``llm`` integration is set up and
the one Core's ``knx`` integration registers when set up from its config entry
(``_knx_core``). ha-mcp's own APIs are registered with
``llm_api.async_register_llm_api``. The bridge is called over a real WebSocket
connection by an admin.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from homeassistant.components.knx.llm_api import KNXLLMAPI
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import llm
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import DOMAIN

from ._component_core import ws_result
from ._knx_core import set_up_llm_apis
from ._llm_api_helpers import llm_context, registered_apis


async def _apis(component_ws: Any) -> dict[str, dict[str, Any]]:
    result = await ws_result(component_ws, "ha_mcp_tools/llm_tools")
    assert result["status"] == "available"
    return {api["id"]: api for api in result["apis"]}


@pytest.fixture
async def core_apis(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    await set_up_llm_apis(hass, monkeypatch)


@pytest.mark.usefixtures("core_apis")
async def test_each_tool_is_listed_with_the_annotations_core_gives_it(
    hass: HomeAssistant, component_ws: Any
) -> None:
    apis = await _apis(component_ws)

    knx = next(api for api in llm.async_get_apis(hass) if api.id == "knx")
    instance = await knx.async_get_api_instance(llm_context())
    listed = {tool["name"]: tool for tool in apis["knx"]["tools"]}
    assert {
        name: (tool["annotations"], tool["integration"])
        for name, tool in listed.items()
    } == {
        tool.name: (dataclasses.asdict(tool.annotations), tool.integration)
        for tool in instance.tools
    }
    assert listed["create_entity"]["annotations"]["read_only"] is False
    assert {"assist", "homeassistant"} <= apis.keys()


@pytest.mark.usefixtures("core_apis")
async def test_a_selector_parameter_is_described_with_the_apis_own_serializer(
    component_ws: Any,
) -> None:
    apis = await _apis(component_ws)

    tools = {tool["name"]: tool for tool in apis["homeassistant"]["tools"]}
    # Its template parameter is cv.string, which only the API's own
    # selector_serializer describes; Core's validator adapter leaves it undescribed.
    assert tools["homeassistant__render_template"]["description_complete"] is True


@pytest.mark.usefixtures("core_apis")
async def test_ha_mcps_own_apis_are_not_listed(
    hass: HomeAssistant, component_ws: Any
) -> None:
    entry = MockConfigEntry(domain=DOMAIN, title="HA-MCP Server")
    entry.add_to_hass(hass)
    await llm_api.async_register_llm_api(
        hass, entry, port=9584, secret_path="/private_x"
    )
    own = {api_id for api_id in registered_apis(hass) if api_id.startswith(DOMAIN)}
    assert own

    assert not own & (await _apis(component_ws)).keys()


@pytest.mark.usefixtures("core_apis")
async def test_an_api_that_fails_to_build_is_reported_without_losing_the_others(
    component_ws: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refuse(self: KNXLLMAPI, llm_context: llm.LLMContext) -> llm.APIInstance:
        raise HomeAssistantError("KNX project not loaded")

    monkeypatch.setattr(KNXLLMAPI, "async_get_api_instance", refuse)

    apis = await _apis(component_ws)

    assert apis["knx"]["error"] == "HomeAssistantError: KNX project not loaded"
    assert "tools" not in apis["knx"]
    assert apis["homeassistant"]["tools"]


@pytest.mark.usefixtures("core_apis")
async def test_a_tool_that_cannot_be_listed_fails_only_its_api(
    component_ws: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = KNXLLMAPI.async_get_api_instance

    async def broken_tool(
        self: KNXLLMAPI, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        instance = await build(self, llm_context)
        monkeypatch.setattr(instance.tools[0], "annotations", None)
        return instance

    monkeypatch.setattr(KNXLLMAPI, "async_get_api_instance", broken_tool)

    apis = await _apis(component_ws)

    assert apis["knx"]["error"].startswith("TypeError")
    assert "tools" not in apis["knx"]
    assert apis["homeassistant"]["tools"]


async def test_info_advertises_llm_tools(component_ws: Any) -> None:
    info = await ws_result(component_ws, "ha_mcp_tools/info")

    assert "llm_tools" in info["capabilities"]
