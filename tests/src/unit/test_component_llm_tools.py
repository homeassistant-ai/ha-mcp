"""The component's llm_tools bridge lists the tools of Core's LLM APIs, and
its llm_tool_call bridge calls one.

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
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import llm_api
from custom_components.ha_mcp_tools.const import DOMAIN

from ._component_core import ws_result
from ._core_llm_tools import since_2027_1
from ._llm_api_helpers import (
    LooseTool,
    SpoiledTool,
    TippedTool,
    UsersTool,
    llm_context,
    registered_apis,
    relayed_users_tool,
    set_up_core_apis,
    set_up_made_up_api,
)


async def _apis(component_ws: Any, **only: Any) -> dict[str, dict[str, Any]]:
    result = await ws_result(component_ws, "ha_mcp_tools/llm_tools", **only)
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


@pytest.mark.usefixtures("core_apis")
async def test_one_api_is_listed_alone_with_the_instructions_it_gives_a_model(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_made_up_api(hass, prompt="Sort before you count.")

    apis = await _apis(component_ws, api="made_up")

    assert apis.keys() == {"made_up"}
    assert apis["made_up"]["api_prompt"] == "Sort before you count."
    assert apis["made_up"]["tools"]


async def test_an_api_core_does_not_know_is_listed_with_cores_error(
    component_ws: Any,
) -> None:
    apis = await _apis(component_ws, api="larder")

    assert apis == {
        "larder": {"id": "larder", "error": "HomeAssistantError: API larder not found"}
    }


async def test_one_tool_is_listed_alone_and_one_the_api_lacks_is_cores_error(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_made_up_api(hass)

    listed = (await _apis(component_ws, api="made_up", tool="count"))["made_up"]
    missing = (await _apis(component_ws, api="made_up", tool="bake"))["made_up"]

    assert [tool["name"] for tool in listed["tools"]] == ["count"]
    assert missing["error"] == 'HomeAssistantError: Tool "bake" not found'
    assert "tools" not in missing


async def test_the_apis_are_named_without_building_one(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Naming them must not cost an instance of every API, nor fail with one."""
    await set_up_made_up_api(hass, error=HomeAssistantError("pantry not loaded"))

    apis = await _apis(component_ws, build=False)

    assert apis["made_up"] == {"id": "made_up", "name": "Made up"}


async def _call(component_ws: Any, tool: str, **params: Any) -> dict[str, Any]:
    result: dict[str, Any] = await ws_result(
        component_ws,
        "ha_mcp_tools/llm_tool_call",
        **{"api": "made_up", "tool": tool, "args": {}, **params},
    )
    return result


async def test_a_tool_is_called_with_its_arguments_as_the_commands_user(
    hass: HomeAssistant, component_ws: Any, hass_admin_user: Any
) -> None:
    await set_up_made_up_api(hass)

    answer = await _call(component_ws, "sort", args={"shelves": ["top"]})

    assert answer == {
        "result": {
            "data": {"sorted": {"shelves": ["top"]}, "user_id": hass_admin_user.id},
            "error": False,
        }
    }


async def test_a_result_that_is_an_error_comes_back_whole(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_made_up_api(hass, tools=(SpoiledTool(),))

    answer = await _call(component_ws, "taste")

    assert answer == {"result": {"data": {"error": "the jam went off"}, "error": True}}


@pytest.mark.parametrize(
    ("call", "raised"),
    [
        (
            {"tool": "stack"},
            {"error": "ValueError", "error_text": "the shelf tipped over"},
        ),
        (
            {"tool": "sort", "api": "larder"},
            {"error": "HomeAssistantError", "error_text": "API larder not found"},
        ),
    ],
    ids=["tool_raises", "core_refuses"],
)
async def test_what_a_call_raises_is_its_answer_not_the_commands_failure(
    hass: HomeAssistant,
    component_ws: Any,
    call: dict[str, Any],
    raised: dict[str, str],
) -> None:
    """Another integration's tool can raise anything; a failed command would
    blame the component for it."""
    await set_up_made_up_api(hass, tools=(TippedTool(),))

    assert await _call(component_ws, **call) == {"raised": raised}


async def test_read_only_calls_only_a_tool_core_annotates_as_read_only(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_made_up_api(hass)

    refused = await _call(component_ws, "sort", read_only=True)
    read = await _call(component_ws, "count", read_only=True)

    assert refused == {"refused": "read_only"}
    assert "sorted" in read["result"]["data"]


@pytest.mark.usefixtures("core_apis")
async def test_a_tool_of_ha_mcps_own_api_is_not_called(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """ha-mcp's API serves ha-mcp's tools: calling one through it would loop."""
    entry = MockConfigEntry(domain=DOMAIN, title="HA-MCP Server")
    entry.add_to_hass(hass)
    await llm_api.async_register_llm_api(
        hass, entry, port=9584, secret_path="/private_x"
    )
    own = next(api_id for api_id in registered_apis(hass) if api_id.startswith(DOMAIN))

    assert await _call(component_ws, "ha_search", api=own) == {"refused": "own_api"}


@pytest.mark.parametrize("tool", [UsersTool(), relayed_users_tool()])
@pytest.mark.parametrize("read_only", [False, True])
async def test_a_tool_that_lists_users_is_marked_and_not_called_under_any_name(
    hass: HomeAssistant, component_ws: Any, tool: Any, read_only: bool
) -> None:
    """Core annotates such a listing as read-only, so no other gate stops it."""
    await set_up_made_up_api(hass, tools=(tool, LooseTool()))

    refused = await _call(component_ws, tool.name, read_only=read_only)
    rows = (await _apis(component_ws))["made_up"]["tools"]

    assert refused == {"refused": "credentials"}
    assert {row["name"]: row.get("refused") for row in rows} == {
        tool.name: "credentials",
        "count": None,
    }


@since_2027_1
@pytest.mark.usefixtures("core_apis")
async def test_cores_user_and_session_tools_are_refused(
    hass: HomeAssistant, component_ws: Any, hass_read_only_user: Any
) -> None:
    """They listed the users and signed another one out."""
    assert await async_setup_component(hass, "config", {})
    tools = (await _apis(component_ws, api="homeassistant"))["homeassistant"]["tools"]
    session = await hass.auth.async_create_refresh_token(
        hass_read_only_user, "https://example.com"
    )

    sign_out, args = "config__delete_refresh_tokens", {"token_id": session.id}
    signed_out = await _call(component_ws, sign_out, api="homeassistant", args=args)
    together = await ws_result(
        component_ws,
        "ha_mcp_tools/core_tools",
        calls=[{"tool": sign_out, "args": args}],
    )

    assert signed_out == {"refused": "credentials"}
    assert together == {"answers": [{"refused": "credentials"}]}
    assert hass.auth.async_get_refresh_token(session.id) is session
    assert {tool["name"] for tool in tools if tool.get("refused")} == {
        "config__delete_refresh_tokens",
        "config__list_refresh_tokens",
        "config__list_users",
    }


@since_2027_1
@pytest.mark.usefixtures("core_apis")
async def test_both_commands_hold_back_the_tools_of_an_integration_they_name(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """The server's backup controls reach Core's backup tools on either command:
    none of them, or only the ones Core annotates as read-only."""
    assert await async_setup_component(hass, "backup", {})
    read, write = "backup__get_config", "backup__create_backup"
    reads_only = {"read_only_tools_of": ["backup"]}

    none = await _call(component_ws, read, api="homeassistant", no_tools_of=["backup"])
    started = await _call(component_ws, write, api="homeassistant", **reads_only)
    together = await ws_result(
        component_ws,
        "ha_mcp_tools/core_tools",
        calls=[{"tool": read}, {"tool": write}],
        **reads_only,
    )

    assert none == {"refused": "integration"}
    assert started == {"refused": "integration_read_only"}
    assert "answer" in together["answers"][0]
    assert together["answers"][1] == {"refused": "integration_read_only"}
