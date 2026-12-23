"""``ha_mcp_tools/search`` entity hits on a real ``hass``: joins, filters, pages.

States, registry entries, areas, floors, labels and devices are Core's own; the
search runs through Core's WebSocket API (``component_ws``).
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.typing import MockHAClientWebSocket

from .._component_core import ws_result


def _register(
    entity_registry: er.EntityRegistry, entity_id: str, name: str, **kwargs: Any
) -> er.RegistryEntry:
    """A registry entry for ``entity_id`` named ``name``, with a state to match."""
    domain, object_id = entity_id.split(".")
    return entity_registry.async_get_or_create(
        domain,
        "test",
        object_id,
        suggested_object_id=object_id,
        original_name=name,
        **kwargs,
    )


async def _entities(ws: MockHAClientWebSocket, **params: Any) -> list[dict[str, Any]]:
    result = await ws_result(
        ws, "ha_mcp_tools/search", search_types=["entity"], **params
    )
    entities: list[dict[str, Any]] = result["entities"]
    return entities


async def test_search_joins_and_matches_every_registry_dimension(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    area_registry: ar.AreaRegistry,
    floor_registry: fr.FloorRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    """An alias, the area, its floor, a label, the device maker and the name
    each find the lamp, and the hit carries the joined names."""
    upstairs = floor_registry.async_create("Upstairs")
    office = area_registry.async_create("Office", floor_id=upstairs.floor_id)
    garage = area_registry.async_create("Garage")
    favorites = label_registry.async_create("Favorites")
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "lamp")},
        name="Lamp Device",
        manufacturer="Acme",
        model="X1",
    )
    device_registry.async_update_device(device.id, area_id=garage.id)
    lamp = _register(entity_registry, "light.lamp", "Desk Lamp", device_id=device.id)
    entity_registry.async_update_entity(
        lamp.entity_id,
        aliases=["reading light"],
        area_id=office.id,
        labels={favorites.label_id},
    )
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Desk Lamp"})

    (hit,) = await _entities(component_ws, query="reading light")

    assert hit["entity_id"] == "light.lamp"
    assert not {"area", "floor", "labels", "aliases"} & set(hit)
    for query in ("office", "upstairs", "favorites", "acme", "desk lamp"):
        hits = await _entities(component_ws, query=query)
        assert hits, f"expected a hit for {query!r}"
        assert hits[0]["entity_id"] == "light.lamp"


async def test_the_computed_name_alias_uses_cores_display_name(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    """Core's aliases can hold the COMPUTED_NAME sentinel ("the computed name
    is an alias"). Stringified, it showed as a ``ComputedNameType._singleton``
    alias on every carrying entity and was searched as text."""
    lamp = _register(entity_registry, "light.lamp", "Desk Lamp")
    entity_registry.async_update_entity(
        lamp.entity_id, aliases=[er.COMPUTED_NAME, "reading light"]
    )
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Desk Lamp"})

    (hit,) = await _entities(component_ws, query="reading light")

    assert hit["entity_id"] == "light.lamp"
    assert await _entities(component_ws, query="singleton") == []


async def test_domain_filter_keeps_only_that_domain(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})
    hass.states.async_set("switch.kitchen", "on", {"friendly_name": "Kitchen"})

    hits = await _entities(component_ws, query="kitchen", domain_filter="light")

    assert {hit["entity_id"] for hit in hits} == {"light.kitchen"}


async def test_disabled_entity_with_no_state_is_discoverable_on_request(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """It is shown by the name Home Assistant composes from its device."""
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "probe")},
        name="Kitchen Sensor",
    )
    entry = _register(
        entity_registry,
        "sensor.spare",
        "Temperature",
        disabled_by=er.RegistryEntryDisabler.USER,
        device_id=device.id,
        config_entry=config_entry,
        has_entity_name=True,
    )
    assert not await _entities(component_ws, query=entry.entity_id)
    (hit,) = await _entities(component_ws, query=entry.entity_id, include_disabled=True)
    assert (
        hit["entity_id"],
        hit["state"],
        hit["disabled_by"],
        hit["friendly_name"],
    ) == (entry.entity_id, None, "user", "Kitchen Sensor Temperature")


async def test_a_state_without_a_friendly_name_is_shown_by_its_entity_id(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """As the search without the component shows it."""
    hass.states.async_set("sensor.bed_light_level", "1")

    (hit,) = await _entities(component_ws, query="bed_light_level")

    assert hit["friendly_name"] == "sensor.bed_light_level"


async def test_state_filter_compares_without_case(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """An input_select holding "Vacation" matches ``state_filter="vacation"``."""
    hass.states.async_set("light.a", "on", {"friendly_name": "Lamp A"})
    hass.states.async_set("light.b", "off", {"friendly_name": "Lamp B"})
    hass.states.async_set("light.c", "Vacation", {"friendly_name": "Lamp C"})

    off = await _entities(component_ws, query="lamp", state_filter="off")
    vacation = await _entities(component_ws, query="lamp", state_filter="vacation")

    assert [hit["entity_id"] for hit in off] == ["light.b"]
    assert [hit["entity_id"] for hit in vacation] == ["light.c"]


async def test_area_filter_accepts_the_area_name_or_id(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
) -> None:
    office = area_registry.async_create("Office")
    lamp = _register(entity_registry, "light.lamp", "Lamp")
    entity_registry.async_update_entity(lamp.entity_id, area_id=office.id)
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Lamp"})

    assert await _entities(component_ws, query="lamp", area_filter="Office")
    assert await _entities(component_ws, query="lamp", area_filter=office.id)
    assert not await _entities(component_ws, query="lamp", area_filter="Garage")


async def test_a_hidden_entity_is_found_or_left_out(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    _register(
        entity_registry, "light.h", "Hidden One", hidden_by=er.RegistryEntryHider.USER
    )
    hass.states.async_set("light.v", "on", {"friendly_name": "Visible"})
    hass.states.async_set("light.h", "on", {"friendly_name": "Hidden One"})

    shown = await _entities(component_ws, query="light", include_hidden=True)
    left = await _entities(component_ws, query="light", include_hidden=False)

    assert {hit["entity_id"] for hit in shown} == {"light.v", "light.h"}
    assert [hit["entity_id"] for hit in left] == ["light.v"]


async def test_entity_hits_page_with_their_own_total(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    for i in range(5):
        hass.states.async_set(f"light.l{i}", "on", {"friendly_name": f"Lamp {i}"})
    hass.states.async_set("switch.pump", "on", {"friendly_name": "Pump"})

    first = await ws_result(
        component_ws,
        "ha_mcp_tools/search",
        search_types=["entity"],
        query="lamp",
        limit=2,
    )
    last = await ws_result(
        component_ws,
        "ha_mcp_tools/search",
        search_types=["entity"],
        query="lamp",
        limit=2,
        offset=4,
    )

    assert (len(first["entities"]), first["entity_total_matches"]) == (2, 5)
    assert first["entity_has_more"] is True
    assert len(last["entities"]) == 1
    assert last["entity_has_more"] is False


async def test_underscore_and_space_queries_find_the_same_entities(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """e2e test_fuzzy_search_underscore_space_equivalence."""
    hass.states.async_set(
        "input_boolean.guests", "off", {"friendly_name": "We Have Guests"}
    )
    hass.states.async_set("input_boolean.dark_mode", "on", {"friendly_name": "Dark"})
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})

    underscore = await _entities(component_ws, query="input_boolean")
    space = await _entities(component_ws, query="input boolean")

    ids = {hit["entity_id"] for hit in underscore}
    assert ids == {"input_boolean.guests", "input_boolean.dark_mode"}
    assert {hit["entity_id"] for hit in space} == ids


async def test_an_empty_query_matches_every_entity(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    hass.states.async_set("light.a", "on", {"friendly_name": "A"})
    hass.states.async_set("light.b", "on", {"friendly_name": "B"})

    result = await ws_result(
        component_ws, "ha_mcp_tools/search", search_types=["entity"]
    )

    assert result["entity_total_matches"] == 2
    assert [hit["entity_id"] for hit in result["entities"]] == ["light.a", "light.b"]
