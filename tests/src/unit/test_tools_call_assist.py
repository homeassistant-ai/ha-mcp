"""``ha_call_assist`` on the server's own client, connected to a real ``hass``."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.read_only import read_only_request
from ha_mcp.tools import tools_call_assist
from ha_mcp.tools.tools_call_assist import CallAssistTools

from ._command_faults import dropped_on, pooled_socket
from ._switched_states import (
    Devices,
    set_up_call_action,
    set_up_devices,
    set_up_exposed,
)
from ._tool_errors import rejected_call_body


@pytest.fixture(autouse=True)
async def _assist(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools_call_assist, "CONFIRMATION_TIMEOUT_S", 0.3)
    await set_up_call_action(hass)
    for domain in ("intent", "conversation"):
        assert await async_setup_component(hass, domain, {})


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_exposed(hass, {"light.a": "off", "light.b": "off"})


@pytest.fixture
def tool(component_core_client: HomeAssistantClient) -> CallAssistTools:
    return CallAssistTools(component_core_client)


async def test_the_listing_brings_each_tools_fields(
    tool: CallAssistTools, devices: Devices
) -> None:
    listing = await tool.ha_call_assist()

    light = next(t for t in listing["tools"] if t["name"] == "light__HassLightSet")
    assert "brightness" in light["schema"]["properties"]


async def test_a_light_is_switched_and_the_reply_shows_it(
    tool: CallAssistTools, devices: Devices
) -> None:
    reply = await tool.ha_call_assist("intent__HassTurnOn", {"name": "light.a"})

    assert devices.targets() == ["light.a"]
    assert [(s["entity_id"], s["state"]) for s in reply["states"]] == [
        ("light.a", "on")
    ]
    assert reply["result"]["data"]["success"][0]["id"] == "light.a"
    assert not {"partial", "failed"} & reply.keys()


async def test_a_light_that_failed_or_kept_quiet_does_not_read_as_done(
    tool: CallAssistTools, devices: Devices
) -> None:
    lights = {"domain": ["light"]}
    devices.behaviour |= {"light.a": "fail_once", "light.b": "stay"}

    reply = await tool.ha_call_assist("intent__HassTurnOn", lights)

    assert reply["failed"] == {"light.a": "light.a did not answer"}
    assert (reply["partial"], reply["unconfirmed"]) == (True, ["light.b"])

    devices.behaviour["light.b"] = "stay"
    reply = await tool.ha_call_assist("intent__HassTurnOn", lights, wait=False)
    assert "unconfirmed" not in reply


async def test_an_unknown_tool_is_answered_with_the_offered_ones(
    tool: CallAssistTools, devices: Devices
) -> None:
    body = await rejected_call_body(tool.ha_call_assist("HassTurnOn", {"name": "a"}))

    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert "intent__HassTurnOn" in body["offered_tools"]
    assert "exposed" in str(body["error"])


async def test_a_value_of_the_wrong_type_names_the_field_and_its_type(
    tool: CallAssistTools, devices: Devices
) -> None:
    body = await rejected_call_body(
        tool.ha_call_assist(
            "light__HassLightSet", {"name": "light.a", "color": [255, 0, 0]}
        )
    )

    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert body["ha_error"]["error"] == "IntentUnexpectedError"
    assert 'color takes {"type": "string"}' in body["error"]["suggestion"]


async def test_fields_without_a_tool_are_not_taken_for_a_listing(
    tool: CallAssistTools, devices: Devices
) -> None:
    body = await rejected_call_body(tool.ha_call_assist(data={"name": "light.a"}))

    assert "intent__HassTurnOn" in body["offered_tools"]


async def test_an_area_where_every_device_failed_does_not_read_as_done(
    hass: HomeAssistant, tool: CallAssistTools, devices: Devices
) -> None:
    """Core counts the area as done, and raises only for a named device."""
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    er.async_get(hass).async_update_entity("light.a", area_id=area.id)
    devices.behaviour["light.a"] = "fail_after"

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"area": "Kitchen"})
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert "light.a answered too late" in body["error"]["message"]
    assert body["result"]["data"]["success"][0]["type"] == "area"


async def test_a_device_that_cannot_be_switched_says_why(
    hass: HomeAssistant, tool: CallAssistTools, devices: Devices
) -> None:
    hass.states.async_set("sensor.warmth", "20")
    async_expose_entity(hass, "conversation", "sensor.warmth", True)

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "sensor.warmth"})
    )

    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert "does not support" in body["error"]["message"]
    assert "ha_list_services" in str(body["error"])


async def test_a_misplaced_field_is_answered_with_the_tools_own(
    tool: CallAssistTools, devices: Devices
) -> None:
    body = await rejected_call_body(
        tool.ha_call_assist("light__HassLightSet", {"entity_id": "light.a"})
    )

    assert "brightness" in str(body["error"])
    assert "entity ID goes in 'name'" in str(body["error"])


async def test_a_failure_says_to_check_and_why(
    tool: CallAssistTools, devices: Devices
) -> None:
    devices.behaviour |= {"light.a": "fail_after", "light.b": "fail_after"}

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"domain": ["light"]})
    )

    assert "ha_get_state" in str(body["error"])
    assert body["failed"]["light.a"] == "light.a answered too late"


async def test_a_name_that_does_not_exist_is_searched_for(
    tool: CallAssistTools, devices: Devices
) -> None:
    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "Lava lamp"})
    )

    assert "ha_search" in str(body["error"])
    assert "expose_to" not in str(body["error"])


async def test_an_unexposed_entity_says_how_to_reach_it(
    hass: HomeAssistant, tool: CallAssistTools, devices: Devices
) -> None:
    locks = await set_up_devices(hass, {"lock.front": "unlocked"})

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "lock.front"})
    )

    assert body["error"]["code"] == "VALIDATION_FAILED"
    assert "ha_set_entity" in str(body["error"])
    assert locks.calls == []


async def test_a_scene_points_to_its_own_tool(
    hass: HomeAssistant, tool: CallAssistTools, devices: Devices
) -> None:
    assert await async_setup_component(
        hass, "scene", {"scene": {"name": "Movie", "entities": {"light.a": "on"}}}
    )
    await hass.async_block_till_done()

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "Movie"})
    )

    assert body["ha_error"]["no_match_reason"] == "NAME"
    assert "ha_config_set_scene" in str(body["error"])
    assert devices.calls == []


async def test_a_thermostats_own_refusal_reaches_the_caller(
    hass: HomeAssistant, tool: CallAssistTools
) -> None:
    await set_up_exposed(hass, {"climate.hall": "heat"})

    body = await rejected_call_body(
        tool.ha_call_assist(
            "climate__HassClimateSetTemperature",
            {"name": "climate.hall", "temperature": 99},
        )
    )

    assert "99" in body["error"]["message"]


async def test_one_of_several_thermostats_has_to_be_named(
    hass: HomeAssistant, tool: CallAssistTools
) -> None:
    await set_up_exposed(hass, {"climate.hall": "heat", "climate.attic": "heat"})

    body = await rejected_call_body(
        tool.ha_call_assist("climate__HassClimateSetTemperature", {"temperature": 21})
    )

    assert sorted(body["ha_error"]["entities"]) == ["climate.attic", "climate.hall"]
    assert "ha_error.entities" in str(body["error"])


async def test_a_mode_the_entity_lacks_points_to_its_state(
    hass: HomeAssistant, tool: CallAssistTools
) -> None:
    await set_up_exposed(hass, {"humidifier.a": "on"})

    body = await rejected_call_body(
        tool.ha_call_assist(
            "humidifier__HassHumidifierMode", {"name": "humidifier.a", "mode": "turbo"}
        )
    )

    assert "ha_get_state" in str(body["error"])


async def test_a_failure_without_a_text_is_named(
    hass: HomeAssistant, tool: CallAssistTools
) -> None:
    climate = await set_up_exposed(hass, {"climate.hall": "heat"})
    climate.behaviour["climate.hall"] = "time_out"

    body = await rejected_call_body(
        tool.ha_call_assist(
            "climate__HassClimateSetTemperature",
            {"name": "climate.hall", "temperature": 21},
        )
    )

    assert "TimeoutError" in body["error"]["message"]
    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert "ha_get_state" in str(body["error"])


async def test_a_light_that_rejects_what_it_was_sent_may_have_acted(
    hass: HomeAssistant, tool: CallAssistTools, devices: Devices
) -> None:
    """A template light runs actions, and an earlier one may have been done."""

    def reject() -> None:
        raise ServiceValidationError("no such action")

    devices.on_call = reject

    body = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "light.a"})
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["failed"] == {"light.a": "no such action"}


async def test_a_call_that_lost_its_answer_is_not_to_be_repeated(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    """The light may be on: a retry would press a button twice."""
    tool = CallAssistTools(component_core_client)
    await tool.ha_call_assist()
    socket = await pooled_socket(component_core_client)
    with dropped_on(hass, "ha_mcp_tools/assist_control", socket):
        body = await rejected_call_body(
            tool.ha_call_assist("intent__HassTurnOn", {"name": "light.a"})
        )

    assert "may have been applied" in body["error"]["message"]


async def test_read_only_mode_blocks_a_direct_call(
    tool: CallAssistTools, devices: Devices
) -> None:
    call: dict[str, Any] = {"tool": "intent__HassTurnOn", "data": {"name": "light.a"}}
    with read_only_request():
        body = await rejected_call_body(tool.ha_call_assist(**call))

    assert body["error"]["code"] == "READ_ONLY_MODE"
    assert devices.calls == []
