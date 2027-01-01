"""``ha_mcp_tools/call_action`` on a real Home Assistant.

The devices are entities below Core's own integrations (``_switched_states``),
so the services, targets, contexts and state events are Core's.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.components.homeassistant import llm
from homeassistant.components.websocket_api.const import ERR_UNAUTHORIZED
from homeassistant.const import (
    EVENT_CALL_SERVICE,
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
)
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockUser,
    async_capture_events,
)

from custom_components.ha_mcp_tools.websocket_api import call_service

from ._component_core import ws_call, ws_result
from ._switched_states import (
    Devices,
    recording_service,
    set_up_call_action,
    set_up_devices,
)

COMMAND = "ha_mcp_tools/call_action"
# Long enough for a device's own delay, short for a test that expects no change.
WAIT_S = 0.3


async def _run(client: Any, **call: Any) -> dict[str, Any]:
    seen: dict[str, Any] = await ws_result(
        client, COMMAND, **{"timeout": WAIT_S, **call}
    )
    return seen


def _labelled(hass: HomeAssistant, *entity_ids: str) -> str:
    """A label on ``entity_ids``, which a target then reaches without names."""
    label = lr.async_get(hass).async_create("Upstairs")
    for entity_id in entity_ids:
        er.async_get(hass).async_update_entity(entity_id, labels={label.label_id})
    return label.label_id


@pytest.fixture(autouse=True)
async def _call_action(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_devices(
        hass, {"light.a": "off", "light.b": "off", "switch.c": "off"}
    )


async def test_the_call_runs_as_the_commands_user(
    hass: HomeAssistant, component_ws: Any, hass_admin_user: MockUser
) -> None:
    """The logbook names who made a change by its context."""
    recording_service(hass, "test", "ping")
    events = async_capture_events(hass, EVENT_CALL_SERVICE)

    seen = await _run(component_ws, action="test.ping")

    (event,) = events
    assert event.context.user_id == hass_admin_user.id
    assert event.context.id == seen["context_id"]


async def test_a_lock_is_confirmed_when_it_is_locked_not_while_it_is_locking(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"lock.front": "unlocked"})

    seen = await _run(
        component_ws,
        action="lock.lock",
        target={"entity_id": "lock.front"},
        confirm=True,
        expected_state="locked",
    )

    assert seen["unconfirmed"] == []
    assert [state["state"] for state in seen["states"]] == ["locked"]


async def test_a_call_that_changes_nothing_is_confirmed_by_the_repeated_state(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """The thermostat is at 19 °C already: Core reports the state again, which
    no state change shows, and the wait would run out."""
    await set_up_devices(hass, {"climate.hall": "heat"})

    seen = await _run(
        component_ws,
        action="climate.set_temperature",
        target={"entity_id": "climate.hall"},
        data={"temperature": 19},
        confirm=True,
    )

    assert (seen["ok"], seen["unconfirmed"]) == (True, [])


async def test_a_climate_entity_turns_on_to_its_mode_not_to_on(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"climate.hall": "heat"})

    seen = await _run(
        component_ws,
        action="climate.turn_on",
        target={"entity_id": "climate.hall"},
        confirm=True,
        expected_state="on",
    )

    assert (seen["ok"], seen["unconfirmed"]) == (True, [])


async def test_a_target_that_does_not_answer_is_reported_unconfirmed(
    component_ws: Any, devices: Devices
) -> None:
    devices.behaviour["light.b"] = "stay"

    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": ["light.a", "light.b"]},
        confirm=True,
        expected_state="on",
    )

    assert (seen["ok"], seen["unconfirmed"]) == (True, ["light.b"])


async def test_a_label_reaches_only_the_entities_the_action_applies_to(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    label = _labelled(hass, "light.a", "switch.c")

    seen = await _run(
        component_ws, action="light.turn_on", target={"label_id": label}, confirm=True
    )

    assert seen["targets"] == ["light.a"]
    assert seen["expanded"] is True
    assert devices.targets() == ["light.a"]


async def test_what_the_target_names_and_core_lacks_is_listed(
    component_ws: Any, devices: Devices
) -> None:
    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": ["light.a", "light.gone"], "area_id": "nowhere"},
    )

    assert seen["missing"] == {"entity": ["light.gone"], "area": ["nowhere"]}
    assert devices.targets() == ["light.a"]


@pytest.mark.parametrize(
    "fields",
    [
        {"target": {"label_id": "upstairs"}},
        {"data": {"label_id": "upstairs"}},
        {"target": {"label_id": "{{ 'upstairs' }}"}},
        {"target": {"entity_id": "all"}},
        {"target": {"entity_id": "ALL"}},
        {"data": {"entity_id": "all"}},
        {"target": {"entity_id": "group.lights"}},
        {"target": {"label_id": "upstairs", "exclude": {"entity_id": "light.x"}}},
    ],
    ids=[
        "label",
        "label-in-data",
        "template",
        "all",
        "all-in-capitals",
        "all-in-data",
        "group",
        "with-an-exclude",
    ],
)
async def test_no_target_reaches_a_hidden_entity(
    hass: HomeAssistant, component_ws: Any, devices: Devices, fields: dict[str, Any]
) -> None:
    _labelled(hass, "light.a", "light.b")
    assert await async_setup_component(
        hass, "group", {"group": {"lights": {"entities": ["light.a", "light.b"]}}}
    )

    seen = await _run(
        component_ws, **{"action": "light.turn_on", **fields}, hidden=["light.b"]
    )

    assert seen["ok"], seen
    assert devices.targets() == ["light.a"]
    assert "light.b" not in (seen["targets"] or [])
    assert hass.states.is_state("light.b", "off")


async def test_all_of_an_integrations_own_action_leaves_a_hidden_entity_out(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    """Such an action, ``sonos.set_sleep_timer`` for one, runs on entities of
    another domain than its own. This one does not describe which, so the reply
    does not take the integration's switch for a target."""
    async_register_platform_entity_service(
        hass,
        "test",
        "beep",
        entity_domain="light",
        func="async_turn_on",
        schema=None,
    )

    seen = await _run(
        component_ws,
        action="test.beep",
        target={"entity_id": "all"},
        hidden=["light.b"],
    )

    assert seen["ok"], seen
    assert devices.targets() == ["light.a"]
    assert seen["targets"] is None


@pytest.mark.parametrize("domain", ["ha_mcp_tools", "HA_MCP_Tools", " ha_mcp_tools"])
async def test_the_components_own_services_are_refused(
    component_ws: Any, domain: str
) -> None:
    """``get_caller_token`` would open the file services to any caller."""
    reply = await ws_call(
        component_ws, COMMAND, action=f"{domain}.get_caller_token", timeout=0
    )

    assert reply["success"] is False
    assert reply["error"]["code"] == ERR_UNAUTHORIZED


@pytest.mark.parametrize(
    ("service", "reached", "said"),
    [
        ("turn_on", True, "answered too late"),
        ("turn_sideways", False, "light.turn_sideways"),
    ],
    ids=["raised-by-the-action", "no-such-action"],
)
async def test_an_error_says_whether_the_action_was_reached(
    component_ws: Any, devices: Devices, service: str, reached: bool, said: str
) -> None:
    devices.behaviour["light.a"] = "fail_after"

    seen = await _run(
        component_ws, action=f"light.{service}", target={"entity_id": "light.a"}
    )

    assert (seen["ok"], seen["reached_action"]) == (False, reached)
    assert said in seen["answer"]["error"]


@pytest.mark.parametrize(
    "entity_id", ["all", "{{ ['light.a', 'light.b'] }}"], ids=["all", "template"]
)
async def test_a_target_found_by_core_is_confirmed_like_a_named_one(
    component_ws: Any, devices: Devices, entity_id: str
) -> None:
    devices.behaviour["light.b"] = "stay"

    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": entity_id},
        confirm=True,
        expected_state="on",
    )

    assert seen["targets"] == ["light.a", "light.b"]
    assert seen["unconfirmed"] == ["light.b"]


@pytest.mark.parametrize("source", ["target", "data"])
async def test_a_template_that_changes_is_followed_to_the_light_it_picked(
    hass: HomeAssistant, component_ws: Any, source: str
) -> None:
    """Rendered a second time, ``random`` switched one light and had another
    one reported and waited for."""
    lights = [f"light.l{number}" for number in range(12)]
    devices = await set_up_devices(hass, dict.fromkeys(lights, "off"))

    seen = await _run(
        component_ws,
        action="light.turn_on",
        **{source: {"entity_id": f"{{{{ {lights} | random }}}}"}},
        confirm=True,
        expected_state="on",
    )

    assert seen["targets"] == devices.targets()
    assert seen["unconfirmed"] == []


async def test_a_poll_that_finds_nothing_new_does_not_confirm_a_stuck_cover(
    hass: HomeAssistant, component_ws: Any
) -> None:
    covers = await set_up_devices(hass, {"cover.garage": "closed"})
    covers.behaviour["cover.garage"] = "stay"
    garage = covers.by_id["cover.garage"]

    def poll() -> None:
        garage.async_set_context(Context())
        garage.async_write_ha_state()

    covers.on_call = lambda: hass.loop.call_later(WAIT_S / 3, poll)
    seen = await _run(
        component_ws,
        action="cover.open_cover",
        target={"entity_id": "cover.garage"},
        confirm=True,
    )

    assert seen["unconfirmed"] == ["cover.garage"]


async def test_a_slow_target_template_does_not_stop_home_assistant(
    hass: HomeAssistant,
    component_ws: Any,
    devices: Devices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for module in (call_service, llm):
        monkeypatch.setattr(module, "TEMPLATE_RENDER_TIMEOUT", 0.05)
    longest = 0.0

    async def watch() -> None:
        nonlocal longest
        while True:
            before = hass.loop.time()
            await asyncio.sleep(0)
            longest = max(longest, hass.loop.time() - before)

    watcher = hass.async_create_background_task(watch(), "watch the loop")
    loops = "{% for i in range(1000) %}{% for j in range(20000) %}{% endfor %}"
    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": loops + "{% endfor %}light.a"},
    )
    watcher.cancel()

    assert "exceeded the maximum time" in seen["answer"]["error"]
    assert longest < 0.5
    assert devices.calls == []


@pytest.mark.usefixtures("devices")
async def test_a_named_entity_of_another_domain_is_not_awaited(
    component_ws: Any,
) -> None:
    """Core drops it with a log line only; it was waited for and "unconfirmed"."""
    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": ["light.a", "switch.c"]},
        confirm=True,
    )

    assert (seen["targets"], seen["not_applicable"]) == (["light.a"], ["switch.c"])
    assert seen["unconfirmed"] == []


async def test_homeassistant_turn_off_reaches_only_domains_that_have_it(
    hass: HomeAssistant, component_ws: Any
) -> None:
    await set_up_devices(hass, {"light.a": "on", "lock.front": "locked"})
    label = _labelled(hass, "light.a", "lock.front")

    seen = await _run(
        component_ws, action="homeassistant.turn_off", target={"label_id": label}
    )

    assert seen["targets"] == ["light.a"]


LIGHTS = ["light.a", "light.b", "light.c"]


@pytest.fixture(params=[False, True], ids=["listed-members", "integration-group"])
async def room(hass: HomeAssistant, request: pytest.FixtureRequest) -> Devices:
    """A group light over three lights: one that lists its members, as a light
    group does, and one Core keeps the members of, as an MQTT or ZHA group."""
    return await set_up_devices(
        hass,
        {"light.room": "on", **dict.fromkeys(LIGHTS, "on")},
        members={"light.room": LIGHTS},
        integration_groups=request.param,
    )


@pytest.mark.parametrize(
    "target",
    [
        {"entity_id": "light.room", "exclude": {"entity_id": "light.c"}},
        {"entity_id": ["light.room", "light.a", "light.b"]},
        {"label_id": "upstairs", "exclude": {"entity_id": "light.c"}},
        {"entity_id": "all", "exclude": {"entity_id": "light.c"}},
        {"entity_id": "{{ 'light.room' }}", "exclude": {"entity_id": "light.c"}},
    ],
    ids=["excluded", "missing-from-the-named", "from-a-label", "from-all", "template"],
)
async def test_a_call_that_spares_a_member_of_a_targeted_group_does_not_run(
    hass: HomeAssistant, component_ws: Any, room: Devices, target: dict[str, Any]
) -> None:
    """The group would switch the member anyway, as a Hue room did."""
    _labelled(hass, "light.room", *LIGHTS)

    seen = await _run(component_ws, action="light.turn_off", target=target)

    assert seen == {"overreach": {"light.room": ["light.c"]}}
    assert room.calls == []


async def test_other_fields_reach_core_as_they_were_written(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Their names are rendered for the target's sake: their order, and a value
    that is itself template text, are Core's to handle."""
    calls = recording_service(hass, "test", "note")

    await _run(
        component_ws,
        action="test.note",
        data={
            "{{ 'level' }}": 40,
            "level": 20,
            "{{ 'text' }}": "{% raw %}{{ 'literal' }}{% endraw %}",
        },
    )

    assert [dict(call.data) for call in calls] == [
        {"level": 20, "text": "{{ 'literal' }}"}
    ]


async def test_a_target_under_a_templated_field_name_is_judged_and_confirmed(
    component_ws: Any, room: Devices
) -> None:
    """Core renders the names in ``data`` too."""
    named = {"{{ 'entity_id' }}": "light.room"}

    refused = await _run(
        component_ws,
        action="light.turn_on",
        data={**named, "exclude": {"entity_id": "light.c"}},
    )
    assert refused == {"overreach": {"light.room": ["light.c"]}}
    assert room.calls == []

    ran = await _run(
        component_ws,
        action="light.turn_on",
        data={**named, "{{ 'bright' ~ 'ness' }}": 40, "transition": 0},
        confirm=True,
    )
    assert (ran["ok"], ran["targets"]) == (True, ["light.room"])
    assert [call.data.get("brightness") for call in room.calls] == [40]


@pytest.mark.parametrize(
    "target",
    [
        {"entity_id": "light.room"},
        {"entity_id": ["light.room", *LIGHTS]},
        {"label_id": "upstairs"},
        {"label_id": "upstairs", "exclude": {"entity_id": ["light.c", "light.room"]}},
    ],
    ids=["group-alone", "every-member-named", "label", "group-excluded-too"],
)
async def test_a_call_that_spares_no_member_of_its_groups_runs(
    hass: HomeAssistant, component_ws: Any, room: Devices, target: dict[str, Any]
) -> None:
    _labelled(hass, "light.room", *LIGHTS)

    seen = await _run(component_ws, action="light.turn_off", target=target)

    assert seen["ok"] is True
    assert room.calls


async def test_a_member_of_a_group_in_the_group_is_spared_too(
    hass: HomeAssistant, component_ws: Any
) -> None:
    house = await set_up_devices(
        hass,
        {"light.house": "on", "light.floor": "on", "light.nursery": "on"},
        members={"light.house": ["light.floor"], "light.floor": ["light.nursery"]},
    )

    seen = await _run(
        component_ws,
        action="light.turn_off",
        target={"entity_id": "light.house", "exclude": {"entity_id": "light.nursery"}},
    )

    assert seen == {"overreach": {"light.house": ["light.nursery"]}}
    assert house.calls == []


async def test_a_group_and_all_the_lights_in_it_may_be_named_together(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """The group between them is reached through its own light."""
    await set_up_devices(
        hass,
        {"light.house": "on", "light.floor": "on", "light.nursery": "on"},
        members={"light.house": ["light.floor"], "light.floor": ["light.nursery"]},
    )

    seen = await _run(
        component_ws,
        action="light.turn_off",
        target={"entity_id": ["light.house", "light.nursery"]},
    )

    assert seen["ok"] is True


async def test_an_old_style_group_beside_one_of_its_members_does_not_run(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    assert await async_setup_component(
        hass, "group", {"group": {"lights": {"entities": ["light.a", "light.b"]}}}
    )

    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": ["group.lights", "light.a"]},
    )

    assert seen == {"overreach": {"group.lights": ["light.b"]}}
    assert devices.calls == []


async def _core_group(hass: HomeAssistant, kind: str, entities: list[str]) -> str:
    """A group helper as the user creates it in Home Assistant."""
    entry = MockConfigEntry(
        domain="group",
        title="Core group",
        options={
            "group_type": kind,
            "name": "Core group",
            "entities": entities,
            "hide_members": False,
            **({"all": False} if kind == "light" else {}),
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return f"{kind}.core_group"


async def test_a_light_group_helper_would_switch_the_excluded_light(
    hass: HomeAssistant, component_ws: Any, devices: Devices
) -> None:
    group = await _core_group(hass, "light", ["light.a", "light.b"])

    seen = await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": group, "exclude": {"entity_id": "light.b"}},
    )

    assert seen == {"overreach": {group: ["light.b"]}}
    assert devices.calls == []


async def test_core_spares_a_lock_of_a_lock_group_itself(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Core replaces this group with its members, so its own exclude holds."""
    locks = await set_up_devices(
        hass, {"lock.front": "unlocked", "lock.back": "unlocked"}
    )
    group = await _core_group(hass, "lock", ["lock.front", "lock.back"])

    seen = await _run(
        component_ws,
        action="lock.lock",
        target={"entity_id": group, "exclude": {"entity_id": "lock.back"}},
    )

    assert seen["ok"] is True
    assert locks.targets() == ["lock.front"]


async def test_the_visible_locks_of_an_area_group_are_still_locked(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Excluding the group in Core's own block took its other members out too."""
    locks = await set_up_devices(
        hass, {"lock.front": "unlocked", "lock.safe": "unlocked"}
    )
    group = await _core_group(hass, "lock", ["lock.front", "lock.safe"])
    label = _labelled(hass, group, "lock.front", "lock.safe")

    seen = await _run(
        component_ws,
        action="lock.lock",
        target={"label_id": label},
        hidden=["lock.safe"],
    )

    assert seen["ok"] is True
    assert locks.targets() == ["lock.front"]


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("homeassistant.turn_off", {"target": {"label_id": "upstairs"}}),
        (
            "homeassistant.update_entity",
            {"data": {"entity_id": ["light.room", "light.a"]}},
        ),
    ],
    ids=["a-scene-is-not-turned-off", "polling-stays-with-the-named"],
)
async def test_what_the_action_does_not_pass_on_stops_no_call(
    hass: HomeAssistant, component_ws: Any, action: str, fields: dict[str, Any]
) -> None:
    await set_up_devices(
        hass,
        {"light.room": "on", "light.a": "on", "light.b": "on"},
        members={"light.room": ["light.a", "light.b"]},
    )
    assert await async_setup_component(
        hass,
        "scene",
        {"scene": [{"id": "movie", "name": "Movie", "entities": {"light.a": "on"}}]},
    )
    await hass.async_block_till_done()
    _labelled(hass, "scene.movie", "light.b", "light.a")
    if "target" in fields:
        fields = {"target": {**fields["target"], "exclude": {"entity_id": "light.a"}}}

    seen = await _run(component_ws, action=action, **fields)

    assert seen["ok"] is True


async def test_a_number_under_a_lights_entity_id_stops_no_call(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """Only a collection under ``entity_id`` names members; the call failed on
    any other value an entity keeps there."""
    lights = await set_up_devices(hass, {"light.a": "on"})
    label = _labelled(hass, "light.a")
    await hass.async_block_till_done()
    hass.states.async_set("light.a", "on", {"entity_id": 5})

    seen = await _run(
        component_ws, action="light.turn_off", target={"label_id": label}
    )

    assert seen["ok"] is True
    assert lights.targets() == ["light.a"]


async def test_a_group_left_out_for_a_hidden_member_stops_no_call(
    hass: HomeAssistant, component_ws: Any, room: Devices
) -> None:
    label = _labelled(hass, "light.room", *LIGHTS)

    seen = await _run(
        component_ws,
        action="light.turn_off",
        target={"label_id": label, "exclude": {"entity_id": "light.a"}},
        hidden=["light.c"],
    )

    assert seen["targets"] == ["light.b"]
    assert room.targets() == ["light.b"]


@pytest.mark.parametrize(
    "target", [{"label_id": "upstairs"}, {"entity_id": "all"}], ids=["label", "all"]
)
async def test_a_hidden_member_is_not_reached_through_a_group_nobody_named(
    hass: HomeAssistant, component_ws: Any, room: Devices, target: dict[str, Any]
) -> None:
    _labelled(hass, "light.room", *LIGHTS)

    seen = await _run(
        component_ws, action="light.turn_off", target=target, hidden=["light.c"]
    )

    assert seen["targets"] == ["light.a", "light.b"]
    assert sorted(room.targets()) == ["light.a", "light.b"]


async def test_a_templated_exclude_holds_while_something_is_hidden(
    hass: HomeAssistant, component_ws: Any, room: Devices
) -> None:
    """Its commas were split, and Core refused the pieces."""
    label = _labelled(hass, *LIGHTS)

    seen = await _run(
        component_ws,
        action="light.turn_off",
        target={
            "label_id": label,
            "exclude": {"entity_id": "{{ ['light.a', 'light.x'] }}"},
        },
        hidden=["light.c"],
    )

    assert seen["ok"], seen
    assert room.targets() == ["light.b"]


@pytest.mark.usefixtures("devices")
async def test_no_listener_is_left_on_the_bus(
    hass: HomeAssistant, component_ws: Any
) -> None:
    def listening() -> list[int]:
        on_bus = hass.bus.async_listeners()
        events = (EVENT_CALL_SERVICE, EVENT_STATE_CHANGED, EVENT_STATE_REPORTED)
        return [on_bus.get(event, 0) for event in events]

    before = listening()

    await _run(
        component_ws,
        action="light.turn_on",
        target={"entity_id": "light.a"},
        confirm=True,
    )

    assert listening() == before
