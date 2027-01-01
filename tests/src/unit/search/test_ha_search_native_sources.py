"""``ha_search`` finds entities as Home Assistant's own searches do, through the
tool on a real ``hass`` with the component.

A copy of the frontend's quick bar search gives typo matches, Core's
``search__search`` the names, aliases and disabled entities, and Core's related
search the entities of a matched area.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.auth.models import User
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.translation import async_get_translations
from homeassistant.setup import async_setup_component
from homeassistant.util.json import json_loads

from custom_components.ha_mcp_tools import quick_bar_search, search_page
from custom_components.ha_mcp_tools.page_host import (
    CoreAnswers,
    HostedPage,
    shared_page,
)
from custom_components.ha_mcp_tools.search_page import SearchPage
from custom_components.ha_mcp_tools.websocket_api import search_sources
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient

from .._card_definitions_core import CardIndex, cd, real_definitions
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._core_setup import add_test_entry
from .._core_setup import set_up_domain as _set_up
from .._search_tool import search_tools_on

type Search = Callable[..., Awaitable[dict[str, Any]]]
_USER = er.RegistryEntryDisabler.USER


@pytest.fixture
async def search(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Search:
    # The frontend loads "config", which answers its pages.
    for domain in ("config", "llm", "search"):
        assert await async_setup_component(hass, domain, {})
    tools = search_tools_on(component_core_client, tmp_path, monkeypatch)

    async def run(**params: Any) -> dict[str, Any]:
        result: dict[str, Any] = await tools.ha_search(**params)
        return result

    return run


def _ids(result: dict[str, Any]) -> list[str]:
    return [hit["entity_id"] for hit in result["entities"]]


async def test_disabled_by_alone_lists_the_disabled_entities(
    search: Search, entity_registry: er.EntityRegistry
) -> None:
    """The call #3354 asks for; neither entity has a device."""
    for name, reason in (
        ("by_hand", _USER),
        ("by_core", er.RegistryEntryDisabler.HASS),
    ):
        entity_registry.async_get_or_create(
            "sensor", "test", name, suggested_object_id=name, disabled_by=reason
        )

    result = await search(include_disabled=True, disabled_by="user")

    assert _ids(result) == ["sensor.by_hand"]
    assert result["entities"][0]["disabled_by"] == "user"


async def test_a_typo_finds_the_entity_by_default(
    hass: HomeAssistant, search: Search
) -> None:
    hass.states.async_set("light.bed_light", "on", {"friendly_name": "Bed Light"})
    hass.states.async_set("lock.front", "locked", {"friendly_name": "Front door"})

    result = await search(query="bed ligt")

    assert _ids(result) == ["light.bed_light"]
    assert result["search_type"] == "name_search"
    assert not {"score", "match_type"} & set(result["entities"][0])


@pytest.mark.parametrize("query", ["gatway", "conservtory", "schaltr"])
async def test_a_typo_in_what_the_quick_bar_shows_finds_the_entity(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    query: str,
) -> None:
    """The quick bar searches the device, the area and the domain's title in
    Home Assistant's language; Core's own search matches no typo."""
    hass.config.language = "de"
    config_entry = add_test_entry(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "d")},
        name="Gateway",
    )
    area = area_registry.async_create("Conservatory")
    device_registry.async_update_device(device.id, area_id=area.id)
    entity_registry.async_get_or_create(
        "switch",
        "test",
        "pump",
        suggested_object_id="pump",
        original_name="Pump",
        device_id=device.id,
        config_entry=config_entry,
    )
    hass.states.async_set("switch.pump", "on", {"friendly_name": "Pump"})

    assert _ids(await search(query=query)) == ["switch.pump"]


async def test_close_spellings_come_first_and_members_last(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    entity_registry: er.EntityRegistry,
    floor_registry: fr.FloorRegistry,
) -> None:
    """The frontend finds the typo, Core the alias, and the floor its entity."""
    floor = floor_registry.async_create("Cellar")
    area = area_registry.async_create("Workshop", floor_id=floor.floor_id)
    for name in ("x", "y", "z"):
        entity_registry.async_get_or_create(
            "light", "test", name, suggested_object_id=name, original_name=name
        )
    entity_registry.async_update_entity("light.x", area_id=area.id)
    entity_registry.async_update_entity("light.y", aliases=["Cellar"])
    for name, shown in (("x", "Bench"), ("y", "Bulb"), ("z", "Celar")):
        hass.states.async_set(f"light.{name}", "on", {"friendly_name": shown})

    assert _ids(await search(query="cellar")) == ["light.z", "light.y", "light.x"]


async def test_a_state_filter_reaches_the_component(
    hass: HomeAssistant, search: Search
) -> None:
    hass.states.async_set("light.lit", "on")
    hass.states.async_set("light.dark", "off")

    assert _ids(await search(state_filter="on")) == ["light.lit"]


async def test_an_alias_finds_the_entity(
    hass: HomeAssistant, search: Search, entity_registry: er.EntityRegistry
) -> None:
    entry = entity_registry.async_get_or_create(
        "light", "test", "bed", suggested_object_id="bed"
    )
    entity_registry.async_update_entity(entry.entity_id, aliases=["Zorblamp"])
    hass.states.async_set(entry.entity_id, "on", {"friendly_name": "Bed"})

    assert _ids(await search(query="zorblamp")) == ["light.bed"]


@pytest.mark.parametrize("by", ["query", "area_filter"])
async def test_an_area_lists_its_diagnostic_and_disabled_entities(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    by: str,
) -> None:
    area = area_registry.async_create("Conservatory")
    config_entry = add_test_entry(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "d")}, name="Hub"
    )
    device_registry.async_update_device(device.id, area_id=area.id)
    for name, extra in (
        ("battery", {"entity_category": EntityCategory.DIAGNOSTIC}),
        ("spare", {"disabled_by": _USER}),
    ):
        entity_registry.async_get_or_create(
            "sensor",
            "test",
            name,
            suggested_object_id=name,
            device_id=device.id,
            config_entry=config_entry,
            **extra,
        )
    hass.states.async_set("sensor.battery", "80")

    result = await search(**{by: "Conservatory"}, include_disabled=True)

    assert sorted(_ids(result)) == ["sensor.battery", "sensor.spare"]


async def test_disabled_by_skips_the_configuration_search_and_says_so(
    hass: HomeAssistant, search: Search
) -> None:
    await _set_up(
        hass, "scene", [{"id": "scn-1", "name": "Movie Night", "entities": {}}]
    )

    result = await search(query="movie", disabled_by="integration")

    assert not result.get("scenes")
    assert any("disabled_by" in warning for warning in result["warnings"])


@pytest.fixture
async def entities_page(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    label_registry: lr.LabelRegistry,
) -> dict[str, str]:
    """One entity per filter of Settings > Entities, and one outside the registry."""
    assert await async_setup_component(hass, "homeassistant", {})
    entry = add_test_entry(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "box")}
    )
    label = label_registry.async_create("Night")
    other_label = label_registry.async_create("Day")

    def add(name: str, platform: str = "other", **given: Any) -> str:
        entity_id = entity_registry.async_get_or_create(
            "sensor", platform, name, suggested_object_id=name, **given
        ).entity_id
        if "disabled_by" not in given:
            hass.states.async_set(entity_id, "1")
        return entity_id

    add("boxed", device_id=device.id, config_entry=entry)
    add("labelled")
    entity_registry.async_update_entity("sensor.labelled", labels={label.label_id})
    add("warm", original_device_class="temperature")
    entity_registry.async_update_entity("sensor.warm", labels={other_label.label_id})
    hass.states.async_set(
        "sensor.warm", "20", {"device_class": "temperature", "restored": False}
    )
    async_expose_entity(hass, "conversation", "sensor.warm", False)
    hass.states.async_set("sensor.damp", "50", {"device_class": "humidity"})
    add("spoken")
    async_expose_entity(hass, "conversation", "sensor.spoken", True)
    add("off", disabled_by=_USER)
    add("concealed", hidden_by=er.RegistryEntryHider.USER)
    add("gone")
    hass.states.async_set("sensor.gone", "unavailable", {"restored": True})
    hass.states.async_set("sensor.loose", "1")
    return {
        "device": device.id,
        "label": label.label_id,
        "other_label": other_label.label_id,
    }


_LIVE = {"boxed", "labelled", "warm", "spoken", "concealed", "loose", "damp"}
_REGISTERED = {"boxed", "labelled", "warm", "spoken", "off", "concealed", "gone"}


@pytest.mark.parametrize(
    ("filters", "expected"),
    [
        ({"device_filter": "device"}, {"boxed"}),
        ({"status_filter": "hidden,disabled"}, {"concealed", "off"}),
        ({"status_filter": '["hidden", "disabled"]'}, {"concealed", "off"}),
        ({"label_filter": "label"}, {"labelled"}),
        ({"device_class_filter": "temperature"}, {"warm"}),
        ({"integration_filter": "test"}, {"boxed"}),
        ({"integration_filter": "other"}, _REGISTERED),
        ({"voice_assistant_filter": "conversation"}, {"spoken"}),
        ({"voice_assistant_filter": "cloud.alexa"}, set()),
        ({"status_filter": "available"}, _LIVE),
        ({"status_filter": "unavailable"}, {"gone"}),
        ({"status_filter": "restored"}, {"gone"}),
        ({"status_filter": "enabled"}, _LIVE | {"gone"}),
        ({"status_filter": "disabled"}, {"off"}),
        ({"status_filter": "visible"}, _LIVE - {"concealed"} | {"gone", "off"}),
        ({"status_filter": "hidden"}, {"concealed"}),
        ({"status_filter": "readonly"}, {"loose", "damp"}),
        ({"status_filter": "available", "integration_filter": "test"}, {"boxed"}),
        ({"status_filter": ["hidden", "disabled"]}, {"concealed", "off"}),
        ({"device_class_filter": ["temperature", "humidity"]}, {"warm", "damp"}),
        ({"label_filter": ["label", "other_label"]}, {"labelled", "warm"}),
        ({"integration_filter": ["test", "sensor"]}, {"boxed", "loose", "damp"}),
    ],
)
async def test_the_filters_of_the_entities_page(
    search: Search,
    entities_page: dict[str, str],
    filters: dict[str, str | list[str]],
    expected: set[str],
) -> None:
    """Each works without a query and counts only what it keeps."""
    given = {
        name: [entities_page.get(v, v) for v in value]
        if isinstance(value, list)
        else entities_page.get(value, value)
        for name, value in filters.items()
    }

    result = await search(domain_filter="sensor", include_disabled=True, **given)
    alone = await search(**given, limit=1)

    assert set(_ids(result)) == {f"sensor.{name}" for name in expected}
    assert result["entity_total_matches"] == len(expected)
    assert len(alone["entities"]) == min(1, len(expected))
    assert alone["search_type"] == "filter_listing"


@pytest.mark.parametrize(
    ("filters", "listed"),
    [
        ({"status_filter": "asleep"}, "restored"),
        ({"voice_assistant_filter": "hal"}, "conversation"),
    ],
)
async def test_an_unknown_choice_is_refused_with_the_list(
    search: Search, filters: dict[str, str], listed: str
) -> None:
    with pytest.raises(ToolError, match=listed) as refused:
        await search(**filters)
    assert "timeout_seconds" not in str(refused.value)


@pytest.mark.parametrize("empty", [[], "[]", ","])
async def test_a_filter_without_a_value_is_refused(
    search: Search, empty: str | list[str]
) -> None:
    """Passed over, the search would list every light."""
    with pytest.raises(ToolError, match="device_filter must name at least one value"):
        await search(domain_filter="light", device_filter=empty)


async def test_an_empty_string_is_no_filter(
    hass: HomeAssistant, search: Search
) -> None:
    hass.states.async_set("light.lamp", "on")

    result = await search(domain_filter="light", device_filter="")

    assert _ids(result) == ["light.lamp"]


async def test_the_filters_take_the_pages_own_reading(
    hass: HomeAssistant,
    search: Search,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
) -> None:
    """A device brings its child devices' entities, a device class is the
    state's, and an entity without a source belongs to its own domain."""
    entry = add_test_entry(hass)
    strip = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "strip")}
    )
    socket = device_registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={("test", "socket")},
        parent_device_id=strip.id,
    )
    for name, device_id, reason in (
        ("power", strip.id, _USER),
        ("on", socket.id, None),
    ):
        entity_registry.async_get_or_create(
            "sensor",
            "test",
            name,
            suggested_object_id=name,
            config_entry=entry,
            device_id=device_id,
            disabled_by=reason,
            original_device_class="power",
        )
    hass.states.async_set("sensor.on", "1", {"device_class": "power"})
    hass.states.async_set("light.loose", "on")
    hass.states.async_set("light.sourced", "on")
    entity_sources(hass)["light.sourced"] = {"domain": "bridge"}

    device = await search(device_filter=strip.id, include_disabled=True)
    device_class = await search(device_class_filter="power", include_disabled=True)
    integration = await search(integration_filter="light")
    source = await search(integration_filter="bridge")

    assert set(_ids(device)) == {"sensor.power", "sensor.on"}
    assert _ids(device_class) == ["sensor.on"]
    assert _ids(integration) == ["light.loose"]
    assert _ids(source) == ["light.sourced"]


async def test_a_described_card_leaves_the_group_members_readable(
    hass: HomeAssistant, search: Search, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build holds the group rule in several files, each copy with its own
    short names, and the file loaded first decides the copy: after a tile card's
    editor it is one whose rule is called ``i``."""
    members = ["light.a", "light.b"]
    hass.states.async_set("group.lamps", "on", {"entity_id": members})
    build = real_definitions()
    build.describe("tile")
    monkeypatch.setattr(cd, "async_get_definitions", AsyncMock(return_value=build))

    result = await search(
        query="group.lamps", result_fields=["is_group", "member_entity_ids"]
    )

    assert result["entities"] == [{"is_group": True, "member_entity_ids": members}]


async def test_a_label_finds_the_entities_core_reaches_through_it(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    """Core follows a label on an area, and on a device to its child devices.
    Hidden entities are listed, too, and disabled ones when asked for."""
    label = label_registry.async_create("Quasarzone").label_id
    attic = area_registry.async_create("Attic", labels={label})
    config_entry = add_test_entry(hass)
    strip = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "s")}, name="Strip"
    )
    device_registry.async_update_device(strip.id, labels={label})
    outlet = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "s1")},
        name="Outlet",
        parent_device_id=strip.id,
    )
    for name, device_id in (
        ("lamp", None),
        ("spare", None),
        ("outlet", outlet.id),
        ("relay", strip.id),
        ("meter", outlet.id),
    ):
        entity_registry.async_get_or_create(
            "switch",
            "test",
            name,
            suggested_object_id=name,
            original_name=name,
            device_id=device_id,
            config_entry=config_entry,
        )
        hass.states.async_set(f"switch.{name}", "on")
    entity_registry.async_update_entity("switch.lamp", area_id=attic.id)
    entity_registry.async_update_entity(
        "switch.spare", area_id=attic.id, hidden_by=er.RegistryEntryHider.USER
    )
    # An area of its own does not take an entity off the labelled device.
    cellar = area_registry.async_create("Cellar")
    entity_registry.async_update_entity(
        "switch.relay", area_id=cellar.id, hidden_by=er.RegistryEntryHider.USER
    )
    entity_registry.async_update_entity(
        "switch.meter", area_id=cellar.id, disabled_by=_USER
    )

    result = await search(query="quasarzone", include_disabled=True)

    assert sorted(_ids(result)) == [
        "switch.lamp",
        "switch.meter",
        "switch.outlet",
        "switch.relay",
        "switch.spare",
    ]


async def test_equal_matches_come_in_cores_order(
    search: Search, entity_registry: er.EntityRegistry
) -> None:
    """Core's search orders a rank by name, whatever the registry's order."""
    for name in ("Zeta lamp", "alpha lamp", "Mid lamp"):
        entity_registry.async_get_or_create(
            "light", "test", name, original_name=name, disabled_by=_USER
        )

    result = await search(query="lamp", include_disabled=True)

    assert [hit["name"] for hit in result["entities"]] == [
        "alpha lamp",
        "Mid lamp",
        "Zeta lamp",
    ]


async def test_an_exact_entity_id_needs_no_close_spellings(
    hass: HomeAssistant, search: Search
) -> None:
    for number in (1, 2):
        hass.states.async_set(f"sensor.kitchen_temperature_{number}", "20")

    result = await search(query="sensor.kitchen_temperature_1")

    assert _ids(result) == ["sensor.kitchen_temperature_1"]


async def test_a_text_search_needs_no_frontend(
    hass: HomeAssistant, search: Search, card_index: CardIndex
) -> None:
    """Close spellings came from the frontend's code, which an entity search
    then waited for after a start and failed without."""
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Lamp"})
    card_index.frontend.unreadable()

    assert _ids(await search(query="lampp")) == ["light.lamp"]


async def test_a_frontend_without_the_group_rule_is_the_searchs_error(
    hass: HomeAssistant,
    search: Search,
    search_definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("light.lamp", "on")
    # A file that exports no such rule.
    monkeypatch.setattr(search_page, "GROUP_SOURCE", "src/data/system_log.ts")
    monkeypatch.setattr(search_definitions, "shared_page", None)

    with pytest.raises(ToolError, match="could not be read"):
        await search(query="light.lamp", result_fields=["is_group"])


@pytest.mark.parametrize(
    ("filters", "listed"),
    [({}, ["light.lamp"]), ({"status_filter": "available"}, [])],
    ids=["search", "filter"],
)
async def test_a_stopped_frontend_leaves_what_core_found_and_names_the_timeouts(
    hass: HomeAssistant,
    search: Search,
    monkeypatch: pytest.MonkeyPatch,
    filters: dict[str, str],
    listed: list[str],
) -> None:
    """A stopped group read leaves the entities found; an entity no filter saw
    is not listed."""
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Lamp"})
    deadlines: list[float] = []

    def late(when: float) -> None:
        deadlines.append(when)
        raise TimeoutError

    monkeypatch.setattr(search_sources.asyncio, "timeout_at", late)
    before = hass.loop.time()

    result = await search(
        query="lamp",
        result_fields=["entity_id", "is_group"],
        search_timeout=100,
        **filters,
    )

    assert _ids(result) == listed
    assert result["partial"] is True
    assert "Raise search_timeout and reply_timeout" in result["partial_reason"]
    assert len(deadlines) == 1
    assert deadlines[0] - before == pytest.approx(100, abs=5)


def _use[T](
    definitions: cd.CardDefinitions, deadline: float, run: Callable[[SearchPage], T]
) -> T:
    return shared_page(definitions).use(SearchPage, deadline, run)


@pytest.fixture
async def answers(
    hass: HomeAssistant, hass_admin_user: User
) -> AsyncIterator[CoreAnswers]:
    """Core's own answers to what a page asks, as an administrator."""
    # The frontend loads "config", which answers its pages.
    assert await async_setup_component(hass, "config", {})
    core = CoreAnswers(hass, hass_admin_user)
    yield core
    core.close()


_QUICK_BAR = "src/dialogs/quick-bar/ha-quick-bar.ts"
_QUICK_BAR_JS = r"""
function __openQuickBar() { __page.showDialog({ mode: 'entity' }); }
function __quickBarOpened() {
  __within(__page.shadowRoot, 'ha-adaptive-dialog').dispatchEvent(new Event('wa-after-show'));
}
function __find(query) {
  return __within(__page.shadowRoot, 'ha-picker-combo-box').getItems(query, 'entity')
    .filter(function (item) { return item.stateObj; })
    .map(function (item) { return item.stateObj.entity_id; });
}
"""


def _quick_bar_finds(
    definitions: cd.CardDefinitions,
    home: dict[str, Any],
    titles: dict[str, str],
    answers: CoreAnswers,
    queries: list[str],
) -> dict[str, list[str]]:
    """What the installed frontend's own quick bar finds in ``home``."""
    page = HostedPage(definitions, _QUICK_BAR)
    try:
        page.load(_QUICK_BAR_JS)
        page.show("ha-quick-bar", home, answers, titles)
        page.call("__openQuickBar")
        page.settle()
        page.call("__quickBarOpened")
        page.settle()
        return {query: page.call("__find", query) for query in queries}
    finally:
        page.close()


async def test_a_text_finds_what_the_frontends_quick_bar_finds(
    hass: HomeAssistant,
    search: Search,
    search_definitions: cd.CardDefinitions,
    answers: CoreAnswers,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The search is a copy of the quick bar's: a frontend release that changes
    its search fails here, and the copy follows."""
    config_entry = add_test_entry(hass)
    for room in ("Kitchen", "Küche", "Conservatory", "Garage"):
        area = area_registry.async_create(room)
        device = device_registry.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={("test", room)},
            name=f"{room} Gateway",
        )
        device_registry.async_update_device(device.id, area_id=area.id)
        for domain, name in (
            ("sensor", "Temperature"),
            ("sensor", "Signal strength"),
            ("light", "Ceiling lamp"),
            ("switch", "Pump"),
        ):
            entry = entity_registry.async_get_or_create(
                domain,
                "test",
                f"{room} {name}",
                original_name=name,
                has_entity_name=True,
                device_id=device.id,
                config_entry=config_entry,
            )
            hass.states.async_set(
                entry.entity_id, "on", {"friendly_name": f"{room} Gateway {name}"}
            )
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Lamp"})
    hass.states.async_set("sensor.east", "on", {"friendly_name": "Øst"})
    # A vowel sign that Fuse.js drops and Unicode does not call combining.
    hass.states.async_set("sensor.sitting_room", "on", {"friendly_name": "बैठक"})
    # A no-break space and a tab part two words, as a space does.
    hass.states.async_set("sensor.a_door", "on", {"friendly_name": "Front Door"})
    hass.states.async_set("sensor.b_door", "on", {"friendly_name": "Back\u00a0Door"})
    hass.states.async_set("sensor.c_door", "on", {"friendly_name": "Side\tDoor"})
    # Too good a match for a number to tell apart: the word is their name,
    # their friendly name and their area, and one has it in its ID as well.
    zed = area_registry.async_create("Zed")
    for object_id in ("alpha_thing", "zed"):
        entry = entity_registry.async_get_or_create(
            "sensor",
            "test",
            f"zed {object_id}",
            suggested_object_id=object_id,
            original_name="Zed",
            config_entry=config_entry,
        )
        entity_registry.async_update_entity(entry.entity_id, area_id=zed.id)
        hass.states.async_set(entry.entity_id, "on", {"friendly_name": "Zed"})
    states = sorted(hass.states.async_all(), key=lambda state: state.entity_id)
    home = {
        "states": {s.entity_id: json_loads(s.as_dict_json) for s in states},
        "entities": {
            e.entity_id: json_loads(e.partial_json_repr)
            for e in entity_registry.entities.values()
            if e.partial_json_repr is not None
        },
        "devices": {
            d.id: json_loads(d.json_repr)
            for d in device_registry.devices
            if d.json_repr is not None
        },
        "areas": {
            a.id: {"area_id": a.id, "name": a.name, "floor_id": a.floor_id}
            for a in area_registry.async_list_areas()
        },
        "floors": {},
        "config": hass.config.as_dict(),
        "language": hass.config.language,
    }
    titles = await async_get_translations(
        hass, hass.config.language, "title", {state.domain for state in states}
    )
    queries = [
        "lamp",
        "lmap",
        "kitchn tempratur",
        "kuche pump",
        "conservatory gatway signal",
        "garage",
        "swich",
        "te",
        "ost",
        "sensor.conservatory_conservatory_gateway_reading_of_the_floor",
        "बठक",
        "door",
        "zed",
        "nothing like it",
    ]

    shown = await hass.async_add_executor_job(
        _quick_bar_finds, search_definitions, home, titles, answers, queries
    )

    assert [query for query, found in shown.items() if not found] == [
        "lmap",
        "nothing like it",
    ]
    copied: list[list[str]] = []
    find = quick_bar_search.find

    def recorded(query: str, items: Any) -> list[str]:
        matches = find(query, items)
        copied.append(list(matches))
        return matches

    monkeypatch.setattr(quick_bar_search, "find", recorded)
    for query, found in shown.items():
        ours = _ids(await search(query=query, limit=100))
        copy_found = copied.pop()
        assert copy_found == found, query
        # What Core's own search finds follows the copy's matches.
        assert ours[: len(found)] == found, query


async def test_searches_do_not_add_up_in_the_pages_memory(
    hass: HomeAssistant, search_definitions: cd.CardDefinitions, answers: CoreAnswers
) -> None:
    """A page that is left is freed: fifteen filters on the kept page grow it by
    less than 8 MB, where pages never freed filled it in some fifty."""
    home = {"states": {}, "config": {"components": []}, "language": "en"}

    def grown(page: SearchPage) -> int:
        used = []
        for _ in range(15):
            page.filter(home, {}, answers, time.monotonic() + 30)
            used.append(page.page.memory)
        return min(used[-4:]) - min(used[1:5])

    grew = await hass.async_add_executor_job(
        _use, search_definitions, time.monotonic() + 60, grown
    )
    assert grew < 8 * 1024 * 1024


def test_a_search_waits_for_the_page_only_until_its_deadline(
    search_definitions: cd.CardDefinitions,
) -> None:
    def second(_page: SearchPage) -> None:
        with pytest.raises(TimeoutError):
            _use(search_definitions, time.monotonic() + 0.2, lambda _: None)

    _use(search_definitions, time.monotonic() + 30, second)


def test_a_page_that_failed_is_not_used_again() -> None:
    definitions = real_definitions()
    pages: list[SearchPage] = []

    def fail(page: SearchPage) -> None:
        pages.append(page)
        raise ValueError("probe")

    with pytest.raises(ValueError, match="probe"):
        _use(definitions, time.monotonic() + 60, fail)
    _use(definitions, time.monotonic() + 60, pages.append)
    pages[1].page.close()

    assert pages[0] is not pages[1]


async def test_a_search_does_not_outwait_its_timeout_for_the_frontend(
    hass: HomeAssistant, search: Search, card_index: CardIndex
) -> None:
    hass.states.async_set("light.lamp", "on", {"friendly_name": "Lamp"})
    card_index.frontend.hold()

    # The wait for the index ends with search_timeout, not after its own 15 s.
    result = await search(
        query="lamp", status_filter="available", search_timeout=1, reply_timeout=5
    )

    assert result["partial"] is True
    assert "search_timeout" in str(result["warnings"])


async def test_a_word_that_names_many_devices_does_not_hold_up_home_assistant(
    hass: HomeAssistant, device_registry: dr.DeviceRegistry
) -> None:
    """Core's related search reads every automation for each of them."""
    entry = add_test_entry(hass)
    devices = [
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("test", str(number))}
        ).id
        for number in range(5)
    ]
    turns = 0

    async def others() -> None:
        nonlocal turns
        while True:
            turns += 1
            await asyncio.sleep(0)

    task = hass.async_create_background_task(others(), "others")
    matched = {"device": devices, "area": [], "floor": [], "label": []}
    await search_sources.matched_entities(hass, matched)
    task.cancel()

    assert turns >= len(devices)


async def test_a_device_and_an_area_filter_list_what_is_in_both(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    porch, cellar = (area_registry.async_create(n).id for n in ("Porch", "Cellar"))
    entry = add_test_entry(hass)
    first, second = (
        device_registry.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("test", name)}
        ).id
        for name in ("first", "second")
    )
    for name, device_id, area_id in (
        ("both", first, porch),
        ("elsewhere", first, cellar),
        ("other", second, porch),
        ("loose", None, porch),
    ):
        entity_registry.async_get_or_create(
            "light",
            "test",
            name,
            suggested_object_id=name,
            original_name=name,
            device_id=device_id,
            config_entry=entry,
        )
        entity_registry.async_update_entity(f"light.{name}", area_id=area_id)
        hass.states.async_set(f"light.{name}", "on")

    one = await search(device_filter=first, area_filter="Porch")
    two = await search(device_filter=[first, second], area_filter="Porch")

    assert _ids(one) == ["light.both"]
    assert _ids(two) == ["light.both", "light.other"]


def test_a_page_whose_run_failed_is_closed_and_made_again() -> None:
    """What a failed run left of the page is not read by the next one."""
    # Its own page: the shared one must outlive this test.
    definitions = real_definitions()
    deadline = time.monotonic() + 60
    first = _use(definitions, deadline, lambda page: page)

    with pytest.raises(ValueError):
        _use(definitions, deadline, lambda page: page.page.call("__noSuchFunction"))

    second = _use(definitions, deadline, lambda page: page)
    second.page.close()
    assert second is not first


async def test_a_filter_the_entities_page_does_not_have_is_an_error(
    hass: HomeAssistant, search_definitions: cd.CardDefinitions, answers: CoreAnswers
) -> None:
    """The page passes over it and would keep every entity."""
    home = {"states": {}, "config": {"components": []}, "language": "en"}
    deadline = time.monotonic() + 30

    def refused(page: SearchPage) -> None:
        # Caught here: an error that leaves ``use`` closes the shared page.
        with pytest.raises(ValueError, match="the Entities page has no ha-filter-gone"):
            page.filter(home, {"ha-filter-gone": []}, answers, deadline)

    await hass.async_add_executor_job(_use, search_definitions, deadline, refused)


async def test_a_label_does_not_bring_the_area_of_a_labelled_device(
    hass: HomeAssistant,
    search: Search,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    label_registry: lr.LabelRegistry,
) -> None:
    label = label_registry.async_create("Quasarzone").label_id
    attic = area_registry.async_create("Attic")
    config_entry = add_test_entry(hass)
    strip = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "s")}, name="Strip"
    )
    device_registry.async_update_device(strip.id, labels={label}, area_id=attic.id)
    for name, device_id in (("outlet", strip.id), ("neighbour", None)):
        entity_registry.async_get_or_create(
            "switch",
            "test",
            name,
            suggested_object_id=name,
            device_id=device_id,
            config_entry=config_entry,
        )
        hass.states.async_set(f"switch.{name}", "on")
    entity_registry.async_update_entity("switch.neighbour", area_id=attic.id)

    assert _ids(await search(query="quasarzone")) == ["switch.outlet"]


@pytest.mark.parametrize(
    ("name", "value", "known", "warning"),
    [
        (
            "area_filter",
            "Kichen",
            "Kitchen",
            "No area or floor has this ID, name or alias: 'Kichen'.",
        ),
        ("device_filter", "Hub", None, "No device has this ID: 'Hub'."),
        ("label_filter", "Zqtag", "zqtag", "No label has this ID: 'Zqtag'."),
        (
            "integration_filter",
            "no_such",
            "demo",
            "No integration has this domain: 'no_such'.",
        ),
        (
            "integration_filter",
            "no.such",
            "gone_custom",
            "No integration has this domain: 'no.such'.",
        ),
    ],
)
async def test_a_filter_value_that_names_nothing_says_so(
    search: Search,
    area_registry: ar.AreaRegistry,
    label_registry: lr.LabelRegistry,
    entity_registry: er.EntityRegistry,
    name: str,
    value: str,
    known: str | None,
    warning: str,
) -> None:
    """An entity can outlive the integration it came from."""
    area_registry.async_create("Kitchen")
    label_registry.async_create("Zqtag")
    entity_registry.async_get_or_create("sensor", "gone_custom", "x")

    unknown = await search(**{name: value})

    assert unknown["entities"] == []
    assert unknown["warnings"] == [warning]
    if known is not None:
        assert "warnings" not in await search(**{name: known})
