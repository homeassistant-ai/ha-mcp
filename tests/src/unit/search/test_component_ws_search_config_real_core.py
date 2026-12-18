"""``ha_mcp_tools/search`` config and helper hits on a real ``hass``.

Automations, scenes, helpers and config entries are set up by Core, and
``secrets.yaml`` sits in Core's own config directory. The search runs through
Core's WebSocket API (``component_ws``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools.websocket_api.constants import WS_SEARCH

from .._component_core import ws_result
from .._core_setup import set_up_domain as _set_up
from .._core_setup import write_secrets
from .._executor_spy import executor_jobs, jobs_from

_SECRET = "s3cr3tprobevaluexyz"


def _automation(
    alias: str, *, item_id: str | None = None, **data: Any
) -> dict[str, Any]:
    """An automation config; one without ``item_id`` is YAML-only to the search."""
    config: dict[str, Any] = {
        "alias": alias,
        "triggers": [{"trigger": "event", "event_type": "probe"}],
        "actions": [{"action": "notify.x", "data": data}],
    }
    if item_id is not None:
        config["id"] = item_id
    return config


async def _search(ws: MockHAClientWebSocket, **params: Any) -> Any:
    return await ws_result(ws, WS_SEARCH, **params)


def _kind(result: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    return [hit for hit in result["helpers"] if hit["kind"] == kind]


async def test_dependency_search_identifies_entries_without_returning_their_settings(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    entity_id = "input_number.surcharge"
    hass.states.async_set(entity_id, "0.5")
    template_entry = MockConfigEntry(
        domain="test",
        data={"template": "{{ states('input_number.surcharge') }}", "token": _SECRET},
    )
    options_entry = MockConfigEntry(domain="other", options={"sources": [entity_id]})
    for entry in (template_entry, options_entry):
        entry.add_to_hass(hass)

    result = await _search(component_ws, query=entity_id, include_config=True)

    assert {row["entry_id"] for row in result["config_entries"]} == {
        template_entry.entry_id,
        options_entry.entry_id,
    }
    assert _SECRET not in json.dumps(result)
    assert all(
        "data" not in row and "options" not in row for row in result["config_entries"]
    )


async def test_component_reports_the_reference_core_found_in_a_script_target(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _set_up(
        hass,
        "script",
        {
            "kitchen": {
                "sequence": [
                    {
                        "action": "light.turn_on",
                        "target": {"entity_id": "light.kitchen"},
                    }
                ]
            }
        },
    )
    result = await _search(component_ws, query="light.kitchen", search_types=["script"])
    (script,) = result["scripts"]
    assert script["match_in_references"]

    write_secrets(hass, "private_target: light.kitchen\n")
    redacted = await _search(
        component_ws, query="light.kitchen", search_types=["script"]
    )
    assert redacted["scripts"] == []


@pytest.mark.parametrize(
    "stored", ["sensor.kitchenette", "binary_sensor.kitchen"], ids=["after", "before"]
)
async def test_an_entity_id_inside_a_longer_one_is_not_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, stored: str
) -> None:
    hass.states.async_set("sensor.kitchen", "1")
    MockConfigEntry(domain="test", data={"sensor": stored}).add_to_hass(hass)

    result = await _search(
        component_ws, query="sensor.kitchen", search_types=["config_entry"], exact=False
    )

    assert result["config_entries"] == []


async def test_free_text_does_not_search_integration_settings_and_says_so(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    MockConfigEntry(domain="test", data={"notes": "ordinary text"}).add_to_hass(hass)

    result = await _search(
        component_ws, query="ordinary text", search_types=["config_entry"]
    )

    assert result["config_entries"] == []
    assert result["partial"]
    assert "Integration settings were not searched" in result["partial_reason"]


async def test_an_entry_naming_an_entity_without_a_state_is_found(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """A consumer still names an entity that was renamed away or removed."""
    entry = MockConfigEntry(domain="test", data={"sensor": "sensor.kitchenette"})
    entry.add_to_hass(hass)

    result = await _search(
        component_ws, query="sensor.kitchenette", search_types=["config_entry"]
    )

    assert [row["entry_id"] for row in result["config_entries"]] == [entry.entry_id]
    assert not result["partial"]


async def test_an_entity_id_used_as_a_settings_key_is_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """HomeKit keeps per-entity settings under the entity ID."""
    entry = MockConfigEntry(
        domain="test", options={"entity_config": {"camera.door": {"support_audio": 1}}}
    )
    entry.add_to_hass(hass)

    result = await _search(
        component_ws, query="camera.door", search_types=["config_entry"]
    )

    assert [row["entry_id"] for row in result["config_entries"]] == [entry.entry_id]


async def test_a_query_that_is_a_secret_searches_no_integration_settings(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    write_secrets(hass, "private_target: sensor.vault\n")
    MockConfigEntry(
        domain="test", data={"template": "{{ states('sensor.vault') }}"}
    ).add_to_hass(hass)

    result = await _search(component_ws, query="sensor.vault")

    assert result["config_entries"] == []


async def test_a_stored_value_equal_to_a_secret_is_not_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    secret = "https://feed.example/?entity=sensor.kitchen"
    write_secrets(hass, f"feed_url: '{secret}'\n")
    MockConfigEntry(domain="test", data={"url": secret}).add_to_hass(hass)

    result = await _search(
        component_ws, query="sensor.kitchen", search_types=["config_entry"]
    )

    assert result["config_entries"] == []


async def test_integration_settings_are_not_searched_without_the_secret_scrub(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    write_secrets(hass, "plane: [\n")
    MockConfigEntry(domain="test", data={"source": "sensor.kitchen"}).add_to_hass(hass)

    result = await _search(component_ws, query="sensor.kitchen")

    assert result["config_entries"] == []
    assert result["partial"]
    assert "secret scrub was unavailable" in result["partial_reason"]


async def test_an_enforcing_search_omits_integration_settings_naming_a_hidden_entity(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("sensor.hidden", "1")
    hass.states.async_set("sensor.visible", "1")
    MockConfigEntry(
        domain="test", options={"sources": ["sensor.visible", "sensor.hidden"]}
    ).add_to_hass(hass)
    enforcing = {**_HIDING, "enforce": True}

    for query in ("sensor.visible", "sensor.hidden"):
        result = await _search(component_ws, query=query, visibility=enforcing)
        assert result["config_entries"] == []


async def test_an_enforcing_search_omits_the_references_core_finds_for_a_hidden_entity(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.hidden", "on")
    await _set_up(
        hass,
        "script",
        {
            "probe": {
                "sequence": [
                    {"action": "light.turn_on", "target": {"entity_id": "light.hidden"}}
                ]
            }
        },
    )

    result = await _search(
        component_ws,
        query="light.hidden",
        search_types=["script"],
        visibility={"deny_entity_ids": ["light.hidden"], "enforce": True},
    )

    assert result["scripts"] == []


async def test_a_yaml_group_core_relates_is_listed_as_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.lamp", "on")
    await _set_up(hass, "group", {"family": {"entities": ["light.lamp"]}})

    result = await _search(component_ws, query="light.lamp", search_types=["helper"])

    assert [
        (hit["entity_id"], hit["helper_type"], hit["match_in_references"])
        for hit in _kind(result, "reference")
    ] == [("group.family", "group", True)]


async def test_a_person_core_relates_is_listed_as_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("device_tracker.phone", "home")
    await _set_up(
        hass,
        "person",
        [{"id": "pat", "name": "Pat", "device_trackers": ["device_tracker.phone"]}],
    )

    result = await _search(
        component_ws, query="device_tracker.phone", search_types=["helper"]
    )

    assert [
        (hit["entity_id"], hit["helper_type"]) for hit in _kind(result, "reference")
    ] == [("person.pat", "person")]


async def test_an_enforcing_search_omits_a_group_with_a_hidden_member(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.visible", "on")
    hass.states.async_set("sensor.hidden", "on")
    await _set_up(
        hass, "group", {"mixed": {"entities": ["light.visible", "sensor.hidden"]}}
    )

    result = await _search(
        component_ws,
        query="light.visible",
        search_types=["helper"],
        visibility={**_HIDING, "enforce": True},
    )

    assert _kind(result, "reference") == []


async def test_a_group_helper_is_listed_once_as_a_reference(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Its options, Core's Related set and the settings scan all name the member,
    and the one hit says Core relates it, as a YAML group's does."""
    hass.states.async_set("light.kitchen", "on")
    entry = MockConfigEntry(
        domain="group",
        title="Kitchen group",
        options={
            "group_type": "light",
            "name": "Kitchen group",
            "entities": ["light.kitchen"],
            "hide_members": False,
            "all": False,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    result = await _search(component_ws, query="light.kitchen")

    assert [
        (hit["kind"], hit["entry_id"], hit["match_in_references"])
        for hit in result["helpers"]
    ] == [("flow", entry.entry_id, True)]
    assert result["config_entries"] == []
    assert result["config_total_matches"] == 1


@pytest.fixture
async def yaml_and_storage_automations(hass: HomeAssistant) -> None:
    """Both automations have IDs. Only the editor owns UI Auto."""
    saved = _automation("UI Auto", item_id="uid-1")
    await hass.async_add_executor_job(
        Path(hass.config.path("automations.yaml")).write_text, json.dumps([saved])
    )
    await _set_up(
        hass,
        "automation",
        [
            _automation("Package Auto", item_id="package-id", message="YAMLSECRET"),
            saved,
        ],
    )


async def test_a_yaml_body_is_never_sent_and_a_storage_body_is(
    component_ws: MockHAClientWebSocket, yaml_and_storage_automations: None
) -> None:
    result = await _search(component_ws, query="auto", include_config=True)

    by_id = {hit["id"]: hit for hit in result["automations"]}
    assert by_id["package-id"]["config"] is None
    assert "ha_config_get_yaml" in by_id["package-id"]["config_hint"]
    assert by_id["uid-1"]["config"]["id"] == "uid-1"
    assert "config_hint" not in by_id["uid-1"]
    assert all("source" not in hit for hit in by_id.values())
    assert "YAMLSECRET" not in json.dumps(result)


async def test_script_search_returns_only_the_unresolved_editor_body(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    body = {"alias": "Evening routine", "sequence": []}
    await _set_up(hass, "script", {"evening_routine": body})
    path = Path(hass.config.path("scripts.yaml"))
    pending = {**body, "alias": "Pending edit"}
    for document, expected in [
        ("{}", None),
        ("evening_routine: [", None),
        (
            "evening_routine: {alias: !secret example, sequence: []}",
            {**body, "alias": "!secret example"},
        ),
        (json.dumps({"evening_routine": pending}), pending),
        (json.dumps({"evening_routine": body}), body),
    ]:
        await hass.async_add_executor_job(path.write_text, document)
        result = await _search(
            component_ws,
            query="evening routine",
            search_types=["script"],
            include_config=True,
        )
        (hit,) = result["scripts"]
        assert hit["config"] == expected


async def test_a_yaml_body_is_matched_but_withheld(
    component_ws: MockHAClientWebSocket, yaml_and_storage_automations: None
) -> None:
    result = await _search(component_ws, query="yamlsecret", include_config=True)

    (hit,) = result["automations"]
    assert hit["entity_id"] == "automation.package_auto"
    assert hit["match_in_config"] is True
    assert hit["config"] is None
    assert "YAMLSECRET" not in json.dumps(result)


async def test_a_storage_body_is_withheld_without_include_config(
    component_ws: MockHAClientWebSocket, yaml_and_storage_automations: None
) -> None:
    result = await _search(component_ws, query="auto")

    assert result["automations"]
    assert all(hit["config"] is None for hit in result["automations"])
    assert all("config_hint" not in hit for hit in result["automations"])


async def test_a_scene_matches_by_name_and_never_sends_a_body(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _set_up(
        hass,
        "scene",
        [
            {
                "id": "scn-1",
                "name": "Movie Night",
                "icon": "mdi:movie",
                "entities": {"light.tv": "on", "media_player.lr": "playing"},
            }
        ],
    )

    result = await _search(component_ws, query="movie", include_config=True)

    (hit,) = result["scenes"]
    assert hit["name"] == "Movie Night"
    assert "source" not in hit
    assert "config_hint" not in hit
    assert hit["match_in_name"] is True
    assert hit["config"] is None


async def test_a_scene_matches_an_entity_it_sets(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """ "Which scenes touch light.porch" finds the scene by its entity ids."""
    await _set_up(
        hass,
        "scene",
        [{"id": "scn-2", "name": "Evening", "entities": {"light.porch": "on"}}],
    )

    result = await _search(component_ws, query="light.porch", include_config=True)

    (hit,) = result["scenes"]
    assert hit["match_in_config"] is True
    assert hit["config"] is None


async def test_a_scenes_runtime_states_are_neither_matched_nor_sent(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """A scene holds Core ``State`` objects; stringified they were garbage in
    the match corpus and the reply."""
    await _set_up(
        hass,
        "scene",
        [
            {
                "id": "scn-1",
                "name": "Movie Night",
                "entities": {
                    "light.tv": {"state": "on", "effect": "scenegarbagevalue"}
                },
            }
        ],
    )

    by_value = await _search(
        component_ws, query="scenegarbagevalue", include_config=True
    )
    by_name = await _search(component_ws, query="movie", include_config=True)

    assert by_value["scenes"] == []
    assert by_name["scenes"]
    assert "scenegarbagevalue" not in json.dumps(by_name)


_HIDING = {"deny_entity_ids": ["sensor.hidden"]}


@pytest.fixture
async def configs_naming_a_hidden_sensor(hass: HomeAssistant) -> None:
    """A "Probe" record of each config surface names ``sensor.hidden``; the
    "Probe plain" automation does not."""
    await _set_up(
        hass,
        "automation",
        [
            _automation("Probe watcher", message="{{ states('sensor.hidden') }}"),
            _automation("Probe plain", message="hello"),
        ],
    )
    await _set_up(
        hass,
        "scene",
        [{"id": "scn-p", "name": "Probe scene", "entities": {"sensor.hidden": "on"}}],
    )
    await _set_up(
        hass,
        "input_select",
        {"probe_select": {"name": "Probe select", "options": ["sensor.hidden", "x"]}},
    )
    entry = MockConfigEntry(
        domain="template",
        title="Probe template",
        options={
            "template_type": "sensor",
            "name": "Probe template",
            "state": "{{ states('sensor.hidden') }}",
        },
        entry_id="e-probe",
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_an_enforcing_search_omits_the_configs_naming_a_hidden_entity(
    component_ws: MockHAClientWebSocket, configs_naming_a_hidden_sensor: None
) -> None:
    """Enforce mode promises they are left out; they are neither counted nor paged."""
    result = await _search(
        component_ws, query="probe", visibility={**_HIDING, "enforce": True}
    )

    assert [hit["alias"] for hit in result["automations"]] == ["Probe plain"]
    assert (result["scenes"], result["helpers"]) == ([], [])
    assert result["config_total_matches"] == 1


@pytest.mark.parametrize(
    ("message", "listed"),
    [
        pytest.param("level 99sensor.hidden", False, id="run-together"),
        pytest.param("one" + chr(92) + "nsensor.hidden", False, id="after-backslash-n"),
        pytest.param(
            "one" + chr(92) + "nsensor.hidden_2", True, id="another-entity-after-one"
        ),
    ],
)
async def test_an_enforcing_search_finds_a_hidden_id_as_the_output_scan_does(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    message: str,
    listed: bool,
) -> None:
    """The search omits the same records with and without the component: a
    hidden id counts wherever it stands, another entity's own id aside."""
    hass.states.async_set("sensor.hidden_2", "1")
    await _set_up(hass, "automation", [_automation("Probe", message=message)])

    result = await _search(
        component_ws, query="probe", visibility={**_HIDING, "enforce": True}
    )

    assert [hit["alias"] for hit in result["automations"]] == ["Probe"] * listed


@pytest.mark.parametrize(
    ("name", "message", "listed"),
    [
        pytest.param(
            "Front Door Lock Battery",
            "warn when front door lock battery is low",
            False,
            id="as-a-phrase",
        ),
        pytest.param(
            "Front Door Lock Battery",
            "the Front Door Lock Batteryless one",
            True,
            id="runs-on",
        ),
        pytest.param(
            "Front Door Lock Battery",
            "warn when Front Door Lock Battery avg is low",
            True,
            id="part-of-a-visible-name",
        ),
        pytest.param("Home", "Home Assistant started", True, id="single-word"),
        pytest.param("Home Assistant", "Home Assistant started", True, id="product"),
        pytest.param("Home Assistant Core", "Home Assistant Core on", False, id="pre"),
    ],
)
async def test_an_enforcing_search_finds_a_hidden_name_as_the_output_scan_does(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    name: str,
    message: str,
    listed: bool,
) -> None:
    """A config naming the hidden entity by its friendly name is omitted too,
    by the rule that keeps the name out of a tool's output."""
    hass.states.async_set("sensor.hidden", "87", {"friendly_name": name})
    hass.states.async_set(
        "sensor.avg", "80", {"friendly_name": "Front Door Lock Battery avg"}
    )
    await _set_up(hass, "automation", [_automation("Probe", message=message)])

    result = await _search(
        component_ws, query="probe", visibility={**_HIDING, "enforce": True}
    )

    assert [hit["alias"] for hit in result["automations"]] == ["Probe"] * listed


async def test_an_enforcing_search_keeps_a_config_ending_in_a_device_name(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """A hidden entity named after its device does not count, also where the
    name ends a text and a longer hidden name exists."""
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={("test", "door")},
        name="Front Door",
    )
    hass.states.async_set("sensor.hidden", "1", {"friendly_name": "Front Door"})
    hass.states.async_set(
        "sensor.level", "80", {"friendly_name": "Kitchen Battery Level"}
    )
    await _set_up(
        hass, "automation", [_automation("Probe", message="locked the Front Door")]
    )

    result = await _search(
        component_ws,
        query="probe",
        visibility={
            "deny_entity_ids": ["sensor.hidden", "sensor.level"],
            "enforce": True,
        },
    )

    assert [hit["alias"] for hit in result["automations"]] == ["Probe"]


async def test_a_search_that_does_not_enforce_keeps_the_configs_naming_one(
    component_ws: MockHAClientWebSocket, configs_naming_a_hidden_sensor: None
) -> None:
    """Without enforce mode the filter only declutters the entity results."""
    result = await _search(component_ws, query="probe", visibility=_HIDING)

    assert result["config_total_matches"] == 5


async def test_config_hits_share_one_pagination_window(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _set_up(
        hass,
        "automation",
        [_automation(f"Auto {i}", item_id=f"u{i}") for i in range(3)],
    )
    await _set_up(
        hass,
        "scene",
        [{"id": "sid0", "name": "Auto Scene", "entities": {"light.x": "on"}}],
    )

    result = await _search(component_ws, query="auto", limit=2)

    assert result["config_total_matches"] == 4
    assert result["config_has_more"] is True
    assert len(result["automations"]) + len(result["scenes"]) == 2


async def test_search_types_select_the_surfaces_searched(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.k", "on", {"friendly_name": "Kitchen"})
    await _set_up(hass, "automation", [_automation("Kitchen Auto", item_id="uid")])

    entities = await _search(component_ws, query="kitchen", search_types=["entity"])
    automations = await _search(
        component_ws, query="kitchen", search_types=["automation"]
    )

    assert entities["entities"] and not entities["automations"]
    assert automations["automations"] and not automations["entities"]


async def test_a_config_name_substring_scores_100(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Config name hits are binary 100/0 like the server's exact path, not the
    entity 80 tier."""
    await _set_up(hass, "automation", [_automation("Kitchen Auto", item_id="uid")])

    result = await _search(component_ws, query="kit", search_types=["automation"])

    (hit,) = result["automations"]
    assert (hit["score"], hit["match_in_name"]) == (100, True)


async def test_a_domain_that_is_not_set_up_is_counted_inaccessible(
    component_ws: MockHAClientWebSocket,
) -> None:
    result = await _search(component_ws, query="x", search_types=["automation"])

    assert result["automations"] == []
    assert result["diagnostics"]["config_components_inaccessible"] == 1


def _template_helper(hass: HomeAssistant, options: dict[str, Any]) -> None:
    MockConfigEntry(
        domain="template",
        title="Sun Sensor",
        options=options,
        data={"api_key": "DATA_SECRET_XYZ"},
        entry_id="e1",
    ).add_to_hass(hass)


async def test_flow_helper_options_are_searched_and_entry_data_never_sent(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    options = {"state": "{{ is_state('sun.sun', 'above_horizon') }}"}
    _template_helper(hass, options)

    result = await _search(component_ws, query="sun", include_config=True)
    by_option = await _search(component_ws, query="above_horizon")

    (hit,) = _kind(result, "flow")
    assert (hit["helper_type"], hit["entry_id"]) == ("template", "e1")
    assert hit["options"] == options
    assert "DATA_SECRET_XYZ" not in json.dumps(result)
    assert "api_key" not in json.dumps(result)
    assert _kind(by_option, "flow")


async def test_flow_helper_options_are_withheld_without_include_config(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    _template_helper(hass, {"state": "x"})

    result = await _search(component_ws, query="sun")

    (hit,) = _kind(result, "flow")
    assert hit["options"] is None


@pytest.mark.parametrize("exact", [True, False])
async def test_flow_helper_options_match_in_both_modes(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, exact: bool
) -> None:
    """Core keeps ``ConfigEntry.options`` as a MappingProxyType; a dict-only
    guard once dropped it and no template helper body was searchable (e2e
    test_deep_search_finds_ui_template_helper)."""
    marker = "deepsearchtemplatebody4471"
    _template_helper(
        hass, {"name": "Template", "state": f"{{{{ states('{marker}') }}}}"}
    )

    result = await _search(
        component_ws,
        query=marker,
        search_types=["helper"],
        exact=exact,
        include_config=True,
    )

    (hit,) = _kind(result, "flow")
    assert (hit["entry_id"], hit["helper_type"]) == ("e1", "template")
    assert hit["match_in_config"] is True
    assert marker in json.dumps(hit["options"])


async def test_a_collection_helper_is_found_by_its_name(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _set_up(hass, "input_boolean", {"guest_mode": {"name": "Guest Mode"}})

    result = await _search(component_ws, query="guest", search_types=["helper"])

    (hit,) = _kind(result, "collection")
    assert (hit["helper_type"], hit["object_id"]) == ("input_boolean", "guest_mode")
    assert hit["config"] is None


@pytest.fixture
async def house_mode(hass: HomeAssistant) -> None:
    """A YAML input_select whose option value is not in its name."""
    await _set_up(
        hass,
        "input_select",
        {
            "house_mode": {
                "name": "House Mode",
                "options": ["day", "deep_search_option_a", "night"],
            }
        },
    )


async def test_a_collection_helper_is_found_by_an_option_value(
    component_ws: MockHAClientWebSocket, house_mode: None
) -> None:
    """e2e test_deep_search_helper: the value is in the helper's config, not
    its name, like the legacy ``<type>/list`` body search."""
    result = await _search(
        component_ws,
        query="deep_search_option_a",
        search_types=["helper"],
        include_config=True,
    )

    (hit,) = _kind(result, "collection")
    assert hit["helper_type"] == "input_select"
    assert (hit["match_in_config"], hit["match_in_name"]) == (True, False)
    assert "deep_search_option_a" in json.dumps(hit["config"])


async def test_a_collection_helper_body_is_withheld_without_include_config(
    component_ws: MockHAClientWebSocket, house_mode: None
) -> None:
    result = await _search(
        component_ws, query="deep_search_option_a", search_types=["helper"]
    )

    (hit,) = _kind(result, "collection")
    assert hit["config"] is None


async def _stored_mode(hass: HomeAssistant, ws: MockHAClientWebSocket) -> Any:
    """A stored input_select ``Mode``, created the way the frontend does."""
    assert await async_setup_component(hass, "input_select", {})
    return await ws_result(ws, "input_select/create", name="Mode", options=["stored_a"])


async def test_a_stored_helper_is_searched_by_its_stored_config(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """#2901: options set by ``set_options`` are runtime state; search
    matches and sends the stored helper."""
    stored = await _stored_mode(hass, component_ws)
    await hass.services.async_call(
        "input_select",
        "set_options",
        {"entity_id": "input_select.mode", "options": ["runtime_x"]},
        blocking=True,
    )

    by_stored = await _search(
        component_ws, query="stored_a", search_types=["helper"], include_config=True
    )
    by_runtime = await _search(
        component_ws, query="runtime_x", search_types=["helper"], include_config=True
    )

    (hit,) = _kind(by_stored, "collection")
    assert hit["match_in_config"] is True
    assert hit["config"] == stored
    assert _kind(by_runtime, "collection") == []


async def test_a_yaml_helpers_config_is_searched(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    """A YAML schedule's weekday blocks are only in the config its entity was
    built from, not in its state attributes."""
    await _set_up(
        hass,
        "schedule",
        {"work": {"name": "Work", "monday": [{"from": "07:07:07", "to": "09:00:00"}]}},
    )

    result = await _search(
        component_ws, query="07:07:07", search_types=["helper"], include_config=True
    )
    # Removing the entity cancels the timer it set for its next block.
    entity_registry.async_remove("schedule.work")
    await hass.async_block_till_done()

    assert [hit["entity_id"] for hit in result["helpers"]] == ["schedule.work"]
    assert result["helpers"][0]["match_in_config"] is True


async def test_an_unreadable_entity_registry_makes_the_helper_search_partial(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    """A stored helper whose entity the registry cannot name falls back to its
    state; the search says it is partial instead of hiding the helper."""
    await _stored_mode(hass, component_ws)

    with patch.object(
        entity_registry,
        "async_get_entity_id",
        side_effect=RuntimeError("registry unavailable"),
    ):
        result = await _search(component_ws, query="mode", search_types=["helper"])

    assert result["partial"] is True
    assert [hit["entity_id"] for hit in result["helpers"]] == ["input_select.mode"]


@pytest.fixture
async def leaky_automation(hass: HomeAssistant) -> None:
    """A YAML automation whose body holds a resolved secret and a plain token."""
    await _set_up(
        hass,
        "automation",
        [_automation("Leaky Auto", api_password=_SECRET, message="normalbodytoken")],
    )


async def test_a_resolved_secret_never_matches_but_a_plain_token_does(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, leaky_automation: None
) -> None:
    """A match on a resolved ``!secret`` would make ``ha_search`` a probe
    oracle: query a suspected secret, confirm it through ``match_in_config``."""
    write_secrets(hass, f"api_password: {_SECRET}\n")

    by_secret = await _search(component_ws, query=_SECRET, search_types=["automation"])
    by_token = await _search(
        component_ws, query="normalbodytoken", search_types=["automation"]
    )

    assert by_secret["automations"] == []
    assert any(hit["match_in_config"] for hit in by_token["automations"])


async def test_a_resolved_secret_never_matches_in_fuzzy_mode(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, leaky_automation: None
) -> None:
    write_secrets(hass, f"api_password: {_SECRET}\n")

    result = await _search(
        component_ws, query=_SECRET, search_types=["automation"], exact=False
    )

    assert result["automations"] == []


async def test_a_flow_helper_option_holding_a_secret_never_matches(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    write_secrets(hass, f"api_password: {_SECRET}\n")
    _template_helper(hass, {"state": _SECRET, "name": "Sun Sensor"})

    result = await _search(component_ws, query=_SECRET, search_types=["helper"])

    assert _kind(result, "flow") == []


async def test_without_secrets_yaml_the_value_matches(
    component_ws: MockHAClientWebSocket, leaky_automation: None
) -> None:
    """The scrub is what blocks the match, and its absence blocks nothing."""
    result = await _search(component_ws, query=_SECRET, search_types=["automation"])

    assert result["automations"]


async def test_the_default_search_scrubs_secrets(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, leaky_automation: None
) -> None:
    """No ``search_types`` means every surface, the config ones included."""
    write_secrets(hass, f"api_password: {_SECRET}\n")

    result = await _search(component_ws, query=_SECRET)

    assert result["automations"] == []


async def test_an_entity_only_search_never_reads_secrets_yaml(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The scrub only applies to config and helper bodies (perf gate)."""
    write_secrets(hass, f"api_password: {_SECRET}\n")
    hass.states.async_set("light.k", "on", {"friendly_name": "Kitchen"})

    with executor_jobs(hass) as spy:
        result = await _search(component_ws, query="kitchen", search_types=["entity"])

    assert result["entities"]
    assert jobs_from(spy, "secrets") == 0


async def test_a_config_search_reads_secrets_yaml_off_the_event_loop(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket, leaky_automation: None
) -> None:
    write_secrets(hass, f"api_password: {_SECRET}\n")

    with executor_jobs(hass) as spy:
        result = await _search(component_ws, query=_SECRET, search_types=["automation"])

    assert jobs_from(spy, "secrets") == 1
    assert result["automations"] == []
