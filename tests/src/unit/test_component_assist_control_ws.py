"""``ha_mcp_tools/assist_control`` on a real Home Assistant.

The devices are entities below Core's own integrations (``_switched_states``),
so the tools, their schemas, their matching and their errors are Core's.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.components.llm import LLMTools
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent, llm
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockModule,
    async_capture_events,
    mock_integration,
    mock_platform,
)

from ha_mcp.tools.util_helpers import SERVICE_TO_STATE

from ._component_core import ws_result
from ._llm_api_helpers import llm_context
from ._switched_states import (
    RANG,
    SECOND_PHASE_S,
    Devices,
    set_up_call_action,
    set_up_devices,
    set_up_ringing_automation,
)

COMMAND = "ha_mcp_tools/assist_control"
WAIT_S = 0.3


def expose(hass: HomeAssistant, *entity_ids: str) -> None:
    for entity_id in entity_ids:
        async_expose_entity(hass, "conversation", entity_id, True)


def in_kitchen(hass: HomeAssistant, *entity_ids: str) -> None:
    area = ar.async_get(hass).async_get_or_create("Kitchen")
    for entity_id in entity_ids:
        er.async_get(hass).async_update_entity(entity_id, area_id=area.id)


async def _call(client: Any, tool: str, /, **call: Any) -> dict[str, Any]:
    args = call.pop("args")
    reply: dict[str, Any] = await ws_result(
        client,
        COMMAND,
        tool=tool,
        args=args,
        **{
            "confirm": True,
            "timeout": WAIT_S,
            "service_states": SERVICE_TO_STATE,
            **call,
        },
    )
    return reply


def _acted_on(reply: dict[str, Any]) -> list[str]:
    return sorted(
        row["id"]
        for row in reply["result"]["data"]["success"]
        if row["type"] == "entity"
    )


@pytest.fixture(autouse=True)
async def _assist(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)
    for domain in ("intent", "conversation"):
        assert await async_setup_component(hass, domain, {})


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    devices = await set_up_devices(
        hass, {"light.a": "off", "light.b": "off", "switch.c": "off"}
    )
    expose(hass, "light.a", "light.b", "switch.c")
    in_kitchen(hass, "light.a", "light.b", "switch.c")
    return devices


async def _assist_beyond_devices(hass: HomeAssistant) -> None:
    """An exposed script and to-do list, for which Assist has tools too."""
    assert await async_setup_component(
        hass, "script", {"script": {"bedtime": {"sequence": []}}}
    )
    assert await async_setup_component(hass, "todo", {})
    hass.states.async_set("todo.shopping", "0")
    expose(hass, "script.bedtime", "todo.shopping")


async def test_only_device_tools_are_offered(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    """Assist also hands out tools for scripts, to-do lists and timers."""
    await _assist_beyond_devices(hass)

    offered = await ws_result(component_ws, COMMAND)

    names = {tool["name"] for tool in offered["described"]}
    assert {"intent__HassTurnOn", "light__HassLightSet"} <= names
    assert {tool["integration"] for tool in offered["described"]} == {"intent", "light"}
    assert "intent__HassCancelAllTimers" not in names


@pytest.mark.parametrize(
    "tool",
    ["script__bedtime", "todo__HassListAddItem", "homeassistant__GetLiveContext"],
)
async def test_another_assist_tool_is_not_called(
    hass: HomeAssistant, component_ws: Any, devices: Devices, tool: str
) -> None:
    await _assist_beyond_devices(hass)
    api = await llm.async_get_api(hass, llm.LLM_API_ASSIST, llm_context())
    assert tool in {offered.name for offered in api.tools}

    reply = await _call(component_ws, tool, args={"name": "light.a"})

    assert tool not in reply["offered"]
    assert "result" not in reply


@pytest.mark.parametrize(
    ("built_in", "open_world"),
    [
        pytest.param(False, False, id="custom-integration"),
        pytest.param(True, True, id="reaches-outside-the-home"),
    ],
)
async def test_only_cores_tools_for_this_home_are_offered(
    hass: HomeAssistant,
    component_ws: Any,
    devices: Devices,
    built_in: bool,
    open_world: bool,
) -> None:
    """Assist hands an integration's own tools to agents beside its own, and
    they could run anything, ha-mcp's tools included."""
    turn_on = next(h for h in intent.async_get(hass) if h.intent_type == "HassTurnOn")
    tool = llm.IntentTool(
        "made_up__Party",
        turn_on,
        integration="made_up",
        annotations=llm.ToolAnnotations(open_world=open_world),
    )
    mock_integration(hass, MockModule("made_up"), built_in=built_in)
    mock_platform(
        hass, "made_up.llm", Mock(async_get_tools=lambda *_: LLMTools(tools=[tool]))
    )
    assert await async_setup_component(hass, "made_up", {})
    api = await llm.async_get_api(hass, llm.LLM_API_ASSIST, llm_context())
    assert "made_up__Party" in {tool.name for tool in api.tools}

    reply = await _call(component_ws, "made_up__Party", args={"name": "light.a"})

    assert {name.partition("__")[0] for name in reply["offered"]} == {"intent", "light"}


async def test_an_intent_script_in_the_place_of_a_core_tool_is_not_offered(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    ran = async_capture_events(hass, RANG)
    script = {"intent_script": {"HassLightSet": {"action": {"event": RANG}}}}
    assert await async_setup_component(hass, "intent_script", script)

    reply = await _call(component_ws, "light__HassLightSet", args={"name": "light.a"})

    assert "light__HassLightSet" not in reply["offered"]
    assert ran == []


async def test_an_undeclared_field_does_not_switch_the_whole_domain(
    component_ws: Any, devices: Devices
) -> None:
    """Core drops a field it does not know, and the domain alone is every light."""
    reply = await _call(
        component_ws,
        "intent__HassTurnOn",
        args={"entity_id": "light.a", "domain": ["light"]},
    )

    assert reply["problems"]
    assert devices.calls == []


async def test_a_blank_undeclared_field_is_refused_as_a_filled_one(
    component_ws: Any, devices: Devices
) -> None:
    reply = await _call(
        component_ws, "intent__HassTurnOn", args={"entity_id": "", "domain": ["light"]}
    )

    assert "entity_id" in str(reply["problems"])
    assert devices.calls == []


async def test_every_broken_field_is_named_at_once(
    component_ws: Any, devices: Devices
) -> None:
    reply = await _call(
        component_ws,
        "light__HassLightSet",
        args={"name": "light.a", "brightness": 300, "colour": "red"},
    )

    assert "brightness" in str(reply["problems"])
    assert "colour" in str(reply["problems"])
    assert "color" in reply["fields"]


@pytest.mark.parametrize("blank", ["", " ", None])
async def test_a_blank_field_is_core_s_to_judge(
    component_ws: Any, devices: Devices, blank: str | None
) -> None:
    """Core takes it as not given."""
    reply = await _call(
        component_ws, "intent__HassTurnOn", args={"name": "light.a", "area": blank}
    )
    assert _acted_on(reply) == ["light.a"]

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": blank})
    assert reply["refused"] is True


async def test_a_value_that_crashes_core_s_check_is_answered_by_core(
    component_ws: Any, devices: Devices
) -> None:
    """Core's color check raises for the list that rgb_color takes."""
    reply = await _call(
        component_ws,
        "light__HassLightSet",
        args={"name": "light.a", "color": [255, 0, 0]},
    )

    assert reply["raised"] == {
        "error": "IntentUnexpectedError",
        "error_text": "Error handling HassLightSet",
    }
    assert reply["unread"] == {"color": {"type": "string"}}
    assert reply["refused"] is True
    assert "attribute" not in str(reply)
    assert devices.calls == []


async def test_core_says_which_fields_are_given(component_ws: Any) -> None:
    sent = {"area": "Hall", "floor": " ", "name": "", "domain": None, "position": 0}

    reply = await ws_result(component_ws, COMMAND, read=sent)

    assert reply == {"given": {"area": "Hall", "position": 0}}


async def test_a_blank_field_the_tool_needs_reads_as_missing(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"vacuum.a": "docked"})
    expose(hass, "vacuum.a")

    reply = await _call(component_ws, "vacuum__HassVacuumCleanArea", args={"area": ""})

    assert "required" in str(reply["problems"])
    assert "area" in reply["fields"]


async def test_core_offers_no_tool_for_a_hidden_device(
    component_ws: Any, devices: Devices
) -> None:
    """The list would tell that there is one."""
    offered = await ws_result(component_ws, COMMAND, hidden=["light.a", "light.b"])

    names = {tool["name"] for tool in offered["described"]}
    assert "intent__HassTurnOn" in names
    assert "light__HassLightSet" not in names


@pytest.mark.parametrize("confirm", [True, False])
async def test_an_entity_core_cannot_switch_comes_back_with_the_reason(
    hass: HomeAssistant, component_ws: Any, devices: Devices, confirm: bool
) -> None:
    """Core refuses it without calling a service, and only logs why."""
    hass.states.async_set("sensor.warmth", "20")
    expose(hass, "sensor.warmth")

    reply = await _call(
        component_ws,
        "intent__HassTurnOn",
        args={"domain": ["light", "sensor"]},
        confirm=confirm,
    )

    assert _acted_on(reply) == ["light.a", "light.b"]
    assert "does not support" in reply["failed"]["sensor.warmth"]
    assert reply["refused"] is False


async def test_an_area_where_core_refused_every_entity_reads_as_refused(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    """Core still answers with the area as done."""
    hall = ar.async_get(hass).async_get_or_create("Hall")
    sensor = er.async_get(hass).async_get_or_create("sensor", "test", "warmth")
    er.async_get(hass).async_update_entity(sensor.entity_id, area_id=hall.id)
    hass.states.async_set(sensor.entity_id, "20")
    expose(hass, sensor.entity_id)

    reply = await _call(component_ws, "intent__HassTurnOn", args={"area": "Hall"})

    assert reply["failed"].keys() == {sensor.entity_id}
    assert reply["refused"] is True


async def test_an_area_leaves_out_its_hidden_entity(
    component_ws: Any, devices: Devices
) -> None:
    reply = await _call(
        component_ws,
        "intent__HassTurnOn",
        args={"area": "Kitchen", "domain": ["light"]},
        hidden=["light.b"],
    )

    assert devices.targets() == ["light.a"]
    assert "light.b" not in str(reply)


@pytest.mark.parametrize(
    ("target", "reached"),
    [
        ({"area": "Kitchen"}, ["light.a"]),
        # Core takes this name as no name.
        ({"name": "all", "area": "Kitchen"}, ["light.a"]),
        # As with ha_call_service, a group acts on all its members when named.
        ({"name": "light.room"}, ["light.room"]),
        ({"name": "Room"}, ["light.room"]),
    ],
)
async def test_only_a_named_group_reaches_its_hidden_member(
    hass: HomeAssistant,
    component_ws: Any,
    target: dict[str, str],
    reached: list[str],
) -> None:
    devices = await set_up_devices(
        hass,
        {"light.a": "off", "light.room": "off", "light.kept": "off"},
        members={"light.room": ["light.kept"]},
    )
    expose(hass, "light.a", "light.room")
    in_kitchen(hass, "light.a", "light.room")
    er.async_get(hass).async_update_entity("light.room", name="Room")

    await _call(component_ws, "intent__HassTurnOn", args=target, hidden=["light.kept"])

    assert devices.targets() == reached


@pytest.mark.parametrize("hidden", [False, True])
async def test_an_area_leaves_out_its_automation(
    hass: HomeAssistant, component_ws: Any, devices: Devices, hidden: bool
) -> None:
    """Assist would switch an exposed automation of the area off with its lights."""
    automation = await set_up_ringing_automation(hass)
    expose(hass, automation)
    in_kitchen(hass, automation)

    reply = await _call(
        component_ws,
        "intent__HassTurnOff",
        args={"area": "Kitchen"},
        hidden=[automation] if hidden else [],
    )

    assert automation not in str(reply)
    state = hass.states.get(automation)
    assert state is not None and state.state == "on"
    assert _acted_on(reply) == ["light.a", "light.b", "switch.c"]


@pytest.mark.parametrize("name", ["scene.movie", "Movie"])
async def test_a_named_scene_is_not_activated(
    hass: HomeAssistant, component_ws: Any, devices: Devices, name: str
) -> None:
    assert await async_setup_component(
        hass, "scene", {"scene": {"name": "Movie", "entities": {"light.a": "on"}}}
    )
    await hass.async_block_till_done()
    expose(hass, "scene.movie")

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": name})

    assert (reply["refused"], reply["raised"]["no_match_reason"]) == (True, "NAME")
    assert devices.calls == []


async def test_a_group_holding_a_script_is_left_out(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    ran = async_capture_events(hass, RANG)
    assert await async_setup_component(
        hass, "script", {"script": {"ring": {"sequence": [{"event": RANG}]}}}
    )
    assert await async_setup_component(
        hass, "group", {"group": {"evening": {"entities": ["script.ring"]}}}
    )
    await hass.async_block_till_done()
    expose(hass, "group.evening")

    reply = await _call(
        component_ws, "intent__HassTurnOn", args={"name": "group.evening"}
    )
    await hass.async_block_till_done()

    assert reply["raised"]["no_match_reason"] == "NAME"
    assert ran == []


async def test_a_name_shaped_like_an_entity_id_matches_no_friendly_name(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    """The policy gate judged it as the entity ``node.js``, not this switch."""
    er.async_get(hass).async_update_entity("switch.c", name="Node.js")

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": "node.js"})

    assert reply["raised"]["no_match_reason"] == "NAME"
    assert devices.calls == []

    er.async_get(hass).async_update_entity("switch.c", name="node__1.js")
    await _call(component_ws, "intent__HassTurnOn", args={"name": "node__1.js"})
    assert devices.targets() == ["switch.c"]


async def test_core_does_not_find_a_hidden_thermostat(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Core sets one thermostat only, and refuses when it finds two."""
    devices = await set_up_devices(
        hass, {"climate.hall": "heat", "climate.kept": "heat"}
    )
    expose(hass, "climate.hall", "climate.kept")
    call = {"hidden": ["climate.kept"]}
    tool = "climate__HassClimateSetTemperature"

    reply = await _call(
        component_ws, tool, args={"name": "climate.kept", "temperature": 21}, **call
    )
    assert reply["raised"]["no_match_reason"] == "NAME"
    assert devices.calls == []

    await _call(component_ws, tool, args={"temperature": 21}, **call)
    assert devices.targets() == ["climate.hall"]


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ({}, "MULTIPLE_TARGETS"),
        ({"name": "climate.hal"}, "NAME"),
        ({"name": "climate.kept"}, "ASSISTANT"),
    ],
)
async def test_a_thermostat_core_did_not_find_reads_as_refused(
    hass: HomeAssistant, component_ws: Any, target: dict[str, str], reason: str
) -> None:
    await set_up_devices(
        hass, {"climate.hall": "heat", "climate.attic": "heat", "climate.kept": "heat"}
    )
    expose(hass, "climate.hall", "climate.attic")
    async_expose_entity(hass, "conversation", "climate.kept", False)

    reply = await _call(
        component_ws,
        "climate__HassClimateSetTemperature",
        args={**target, "temperature": 21},
    )

    assert (reply["refused"], reply["raised"]["no_match_reason"]) == (True, reason)


@pytest.mark.parametrize(
    ("behaviour", "temperature", "unconfirmed"),
    [("follow", 21, []), ("follow", 19, []), ("stay", 21, ["climate.hall"])],
)
async def test_a_thermostat_is_waited_for(
    hass: HomeAssistant,
    component_ws: Any,
    behaviour: str,
    temperature: int,
    unconfirmed: list[str],
) -> None:
    """It starts at 19, so that one repeats what is set."""
    devices = await set_up_devices(hass, {"climate.hall": "heat"})
    devices.behaviour["climate.hall"] = behaviour
    expose(hass, "climate.hall")

    reply = await _call(
        component_ws,
        "climate__HassClimateSetTemperature",
        args={"name": "climate.hall", "temperature": temperature},
    )

    assert reply["unconfirmed"] == unconfirmed


async def test_a_vacuum_in_another_room_that_is_hidden_is_not_sent_to_clean(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """The room is the one to clean, not where the vacuum is."""
    devices = await set_up_devices(
        hass, {"vacuum.seen": "docked", "vacuum.kept": "docked"}
    )
    expose(hass, "vacuum.seen", "vacuum.kept")
    ar.async_get(hass).async_get_or_create("Kitchen")

    reply = await _call(
        component_ws,
        "vacuum__HassVacuumCleanArea",
        args={"area": "Kitchen"},
        hidden=["vacuum.kept"],
    )

    # Core asks for the rooms of each vacuum it sends.
    assert reply["failed"].keys() == {"vacuum.seen"}
    assert devices.calls == []


async def test_a_humidifier_turned_on_before_it_refused_does_not_read_as_refused(
    hass: HomeAssistant, component_ws: Any
) -> None:
    devices = await set_up_devices(hass, {"humidifier.a": "off"})
    expose(hass, "humidifier.a")
    tool = "humidifier__HassHumidifierSetpoint"

    reply = await _call(
        component_ws, tool, args={"name": "humidifier.a", "humidity": 90}
    )

    assert "turn_on" in [call.command for call in devices.calls]
    assert reply["refused"] is False

    reply = await _call(
        component_ws, tool, args={"name": "humidifier.a", "humidity": 40}
    )

    # Core's result names no entity for this tool.
    assert [state["entity_id"] for state in reply["states"]] == ["humidifier.a"]


async def test_a_setpoint_ignored_after_the_turn_on_is_unconfirmed(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Core turns an off humidifier on first, which says nothing about the rest."""
    devices = await set_up_devices(hass, {"humidifier.a": "off"})
    expose(hass, "humidifier.a")

    def ignore_what_follows() -> None:
        if len(devices.calls) > 1:
            devices.behaviour["humidifier.a"] = "stay"

    devices.on_call = ignore_what_follows

    reply = await _call(
        component_ws,
        "humidifier__HassHumidifierSetpoint",
        args={"name": "humidifier.a", "humidity": 40},
    )

    assert [call.command for call in devices.calls] == ["turn_on", "set_humidity"]
    assert reply["unconfirmed"] == ["humidifier.a"]


async def test_a_setpoint_that_is_followed_after_the_turn_on_is_confirmed(
    hass: HomeAssistant, component_ws: Any
) -> None:
    devices = await set_up_devices(hass, {"humidifier.a": "off"})
    expose(hass, "humidifier.a")

    reply = await _call(
        component_ws,
        "humidifier__HassHumidifierSetpoint",
        args={"name": "humidifier.a", "humidity": 45},
    )

    assert [call.command for call in devices.calls] == ["turn_on", "set_humidity"]
    assert reply["unconfirmed"] == []


async def test_turning_on_late_does_not_confirm_a_setpoint_that_was_ignored(
    hass: HomeAssistant, component_ws: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The report of the turn-on can come after Core sent the setpoint."""
    devices = await set_up_devices(hass, {"humidifier.a": "off"})
    devices.behaviour["humidifier.a"] = "follow_late"
    monkeypatch.setattr(
        devices.by_id["humidifier.a"], "async_set_humidity", AsyncMock()
    )
    expose(hass, "humidifier.a")

    reply = await _call(
        component_ws,
        "humidifier__HassHumidifierSetpoint",
        args={"name": "humidifier.a", "humidity": 45},
    )

    assert hass.states.is_state("humidifier.a", "on")
    assert reply["unconfirmed"] == ["humidifier.a"]


async def test_a_late_failure_comes_back_with_its_reason(
    component_ws: Any, devices: Devices
) -> None:
    """Core stops listening after 0.2 s and would list the light as done."""
    devices.behaviour["light.a"] = "fail_late"
    call = {"args": {"area": "Kitchen", "domain": ["light"]}, "timeout": 2}

    reply = await _call(component_ws, "intent__HassTurnOn", **call)

    assert reply["failed"] == {"light.a": "light.a gave up"}
    assert _acted_on(reply) == ["light.b"]


async def test_only_the_player_that_resumes_is_waited_for(
    hass: HomeAssistant, component_ws: Any
) -> None:
    devices = await set_up_devices(
        hass, {"media_player.a": "playing", "media_player.b": "paused"}
    )
    expose(hass, "media_player.a", "media_player.b")
    await _call(
        component_ws, "media_player__HassMediaPause", args={"name": "media_player.a"}
    )
    await asyncio.sleep(2 * SECOND_PHASE_S)

    reply = await _call(
        component_ws,
        "media_player__HassMediaUnpause",
        args={"domain": ["media_player"]},
    )

    assert _acted_on(reply) == ["media_player.a"]
    assert devices.targets() == ["media_player.a", "media_player.a"]
    assert reply["unconfirmed"] == []


@pytest.mark.parametrize(
    ("behaviour", "unconfirmed"),
    [("follow", []), ("stay", ["media_player.a"])],
)
async def test_a_volume_step_is_waited_for(
    hass: HomeAssistant, component_ws: Any, behaviour: str, unconfirmed: list[str]
) -> None:
    """Core calls no service for it, and a repeated step would count twice."""
    devices = await set_up_devices(hass, {"media_player.a": "playing"})
    devices.behaviour["media_player.a"] = behaviour
    expose(hass, "media_player.a")

    reply = await _call(
        component_ws,
        "media_player__HassSetVolumeRelative",
        args={"name": "media_player.a", "volume_step": "up"},
    )

    assert devices.targets() == ["media_player.a"]
    assert reply["unconfirmed"] == unconfirmed
    assert reply["refused"] is False


async def test_a_lock_is_confirmed_when_it_is_locked_not_while_it_is_locking(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"lock.front": "unlocked"})
    expose(hass, "lock.front")

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": "lock.front"})

    assert [state["state"] for state in reply["states"]] == ["locked"]


async def test_a_dimmed_light_is_waited_for_though_it_is_on(
    hass: HomeAssistant, component_ws: Any
) -> None:
    devices = await set_up_devices(hass, {"light.a": "on"})
    devices.behaviour["light.a"] = "stay"
    expose(hass, "light.a")

    reply = await _call(
        component_ws, "light__HassLightSet", args={"name": "light.a", "brightness": 40}
    )

    assert reply["unconfirmed"] == ["light.a"]


async def test_a_call_without_a_target_reads_as_refused(
    component_ws: Any, devices: Devices
) -> None:
    reply = await _call(component_ws, "intent__HassTurnOn", args={})

    assert reply["refused"] is True


async def test_a_light_already_on_is_not_waited_for(
    component_ws: Any, hass: HomeAssistant
) -> None:
    devices = await set_up_devices(hass, {"light.a": "on"})
    devices.behaviour["light.a"] = "stay"
    expose(hass, "light.a")

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": "light.a"})

    assert reply["unconfirmed"] == []


@pytest.mark.parametrize("unavailable_to_report", [False, True])
async def test_a_camera_already_off_is_not_waited_for(
    hass: HomeAssistant, component_ws: Any, unavailable_to_report: bool
) -> None:
    devices = await set_up_devices(hass, {"camera.a": "idle"})
    if unavailable_to_report:
        devices.behaviour["camera.a"] = "stay"
    expose(hass, "camera.a")

    reply = await _call(component_ws, "intent__HassTurnOff", args={"name": "camera.a"})

    assert reply["unconfirmed"] == []


async def test_a_camera_turned_on_is_confirmed_when_it_is_on(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"camera.a": "idle"})
    expose(hass, "camera.a")

    reply = await _call(component_ws, "intent__HassTurnOn", args={"name": "camera.a"})

    assert reply["unconfirmed"] == []
    assert [row["state"] for row in reply["states"]] == ["streaming"]


@pytest.mark.parametrize(
    ("behaviour", "state", "unconfirmed"),
    [("follow", "idle", []), ("off", "streaming", ["camera.a"])],
)
async def test_a_camera_is_confirmed_when_it_is_off_not_by_any_report(
    hass: HomeAssistant,
    component_ws: Any,
    behaviour: str,
    state: str,
    unconfirmed: list[str],
) -> None:
    """Its state is "idle" when it is off, never "off". Here "off" settles on a
    report that changes nothing, as this camera has no such state."""
    devices = await set_up_devices(hass, {"camera.a": "streaming"})
    devices.behaviour["camera.a"] = behaviour
    expose(hass, "camera.a")

    reply = await _call(component_ws, "intent__HassTurnOff", args={"name": "camera.a"})

    assert reply["unconfirmed"] == unconfirmed
    assert [row["state"] for row in reply["states"]] == [state]


async def test_a_cover_told_to_turn_off_closes_and_its_report_confirms_it(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Turning a cover off closes it: it never reports "off"."""
    await set_up_devices(hass, {"cover.door": "open"})
    expose(hass, "cover.door")

    reply = await _call(
        component_ws, "intent__HassTurnOff", args={"name": "cover.door"}
    )

    assert reply["unconfirmed"] == []
    assert [state["state"] for state in reply["states"]] == ["closed"]


async def test_a_call_leaves_no_intent_behind(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    before = {handler.intent_type for handler in intent.async_get(hass)}

    await _call(component_ws, "intent__HassTurnOn", args={"name": "light.a"})
    await _call(component_ws, "intent__HassTurnOn", args={"name": "nothing"})

    assert {handler.intent_type for handler in intent.async_get(hass)} == before
