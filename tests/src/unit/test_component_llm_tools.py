"""The component's llm_tools bridge lists the tools of Core's LLM APIs.

The APIs are the ones Core registers once its ``llm`` and ``homeassistant``
integrations are set up, and the one a made-up integration registers
(``_llm_api_helpers``). ha-mcp's own APIs are registered with
``llm_api.async_register_llm_api``. The bridge is called over a real WebSocket
connection by an admin.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import DOMAIN

from ._component_core import ws_result
from ._llm_api_helpers import (
    llm_context,
    registered_apis,
    set_up_core_apis,
    set_up_made_up_api,
)


async def _apis(component_ws: Any) -> dict[str, dict[str, Any]]:
    result = await ws_result(component_ws, "ha_mcp_tools/llm_tools")
    assert result["status"] == "available"
    return {api["id"]: api for api in result["apis"]}


@pytest.fixture
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.mark.usefixtures("core_apis")
async def test_each_tool_is_listed_with_the_annotations_core_gives_it(
    hass: HomeAssistant, component_ws: Any
) -> None:
    apis = await _apis(component_ws)

    api = registered_apis(hass)["homeassistant"]
    instance = await api.async_get_api_instance(llm_context())
    listed = {tool["name"]: tool for tool in apis["homeassistant"]["tools"]}
    assert {
        name: (tool["annotations"], tool["integration"])
        for name, tool in listed.items()
    } == {
        tool.name: (dataclasses.asdict(tool.annotations), tool.integration)
        for tool in instance.tools
    }
    assert listed["homeassistant__call_action"]["annotations"]["read_only"] is False
    assert "assist" in apis


@pytest.mark.usefixtures("core_apis")
async def test_a_parameter_only_the_apis_own_serializer_knows_is_described(
    component_ws: Any,
) -> None:
    apis = await _apis(component_ws)

    tools = {tool["name"]: tool for tool in apis["homeassistant"]["tools"]}
    # Its template parameter is cv.string, which the API's serializer describes.
    schema = tools["homeassistant__render_template"]["schema"]
    assert schema["properties"]["template"]["type"] == "string"


async def test_parameters_are_rendered_as_core_renders_them_for_a_model(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Core names the type beside the choices and writes OpenAPI 3.1, where a
    nullable value is a choice with null."""
    await set_up_made_up_api(hass)

    tool = (await _apis(component_ws))["made_up"]["tools"][0]

    properties = tool["schema"]["properties"]
    assert properties["shelves"]["items"] == {
        "type": "string",
        "enum": ["top", "bottom"],
    }
    assert properties["limit"] == {"anyOf": [{"type": "null"}, {"type": "integer"}]}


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


def _broken_serializer(node: Any) -> Any:
    raise ValueError("no such shelf")


@pytest.mark.usefixtures("core_apis")
@pytest.mark.parametrize(
    ("behaviour", "error"),
    [
        (
            {"error": HomeAssistantError("pantry not loaded")},
            "HomeAssistantError: pantry not loaded",
        ),
        ({"serializer": _broken_serializer}, "ValueError: no such shelf"),
    ],
    ids=["api_not_built", "tool_not_described"],
)
async def test_an_api_that_fails_is_reported_without_losing_the_others(
    hass: HomeAssistant, component_ws: Any, behaviour: dict[str, Any], error: str
) -> None:
    await set_up_made_up_api(hass, **behaviour)

    apis = await _apis(component_ws)

    assert apis["made_up"]["error"] == error
    assert "tools" not in apis["made_up"]
    assert apis["homeassistant"]["tools"]
