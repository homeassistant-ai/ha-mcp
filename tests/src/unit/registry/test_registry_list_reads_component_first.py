"""Which whole registry a read takes from the component, and which from Core.

A read of the area, floor, label, category or device registry asks the
component first: with a component that serves the registry, Core's own list
command for it is not sent.

Each test runs a tool, a search or a helper a tool calls on the server's own
client against a real ``hass`` with the component and reads on Core's side
which commands arrived.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import category_registry as cr
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.bulk_selector import (
    BulkSelectorResolution,
    resolve_bulk_selector,
)
from ha_mcp.tools.component_devices import WS_DEVICE_LIST
from ha_mcp.tools.component_registries import WS_REGISTRIES
from ha_mcp.tools.config_write_helpers import apply_entity_category
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_categories import CategoryTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility.model import VisibilityConfig

from .._command_faults import received
from .._search_tool import _visibility

_AREAS = "config/area_registry/list"
_FLOORS = "config/floor_registry/list"
_LABELS = "config/label_registry/list"
_DEVICES = "config/device_registry/list"
_CATEGORIES = "config/category_registry/list"


@pytest.fixture
async def client(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    floor_registry: fr.FloorRegistry,
    label_registry: lr.LabelRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> HomeAssistantClient:
    """Core with the component and a lamp: ``light.lamp`` on a device in the
    Kitchen, which is on the Ground floor, the device labelled Bright."""
    assert await async_setup_component(hass, "config", {})
    ground = floor_registry.async_create("Ground")
    kitchen = area_registry.async_create("Kitchen", floor_id=ground.floor_id)
    bright = label_registry.async_create("Bright")
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", "lamp")}, name="Lamp"
    )
    device_registry.async_update_device(
        device.id, area_id=kitchen.id, labels={bright.label_id}
    )
    light = entity_registry.async_get_or_create(
        "light", "test", "lamp", suggested_object_id="lamp", device_id=device.id
    )
    hass.states.async_set(light.entity_id, "on", {"friendly_name": "Lamp"})
    return component_core_client


@pytest.fixture
def unfiltered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _visibility(tmp_path, monkeypatch, VisibilityConfig(enabled=False))


@contextmanager
def _reads(hass: HomeAssistant) -> Iterator[dict[str, list[Any]]]:
    """The registry list reads Core receives meanwhile, its own and the component's."""
    with received(
        hass, _AREAS, _FLOORS, _LABELS, _DEVICES, WS_REGISTRIES, WS_DEVICE_LIST
    ) as seen:
        yield seen


def _asked(seen: dict[str, list[Any]]) -> list[str]:
    """The registries the component was asked for, sorted."""
    asked = [kind for msg in seen[WS_REGISTRIES] for kind in msg["registries"]]
    asked.extend("device" for _ in seen[WS_DEVICE_LIST])
    return sorted(asked)


def _core_lists(seen: dict[str, list[Any]]) -> list[str]:
    """Core's own list commands that arrived."""
    return [
        command
        for command in (_AREAS, _FLOORS, _LABELS, _DEVICES)
        for _ in seen[command]
    ]


async def _select_ground_lights(client: HomeAssistantClient) -> BulkSelectorResolution:
    """``ha_bulk_control``'s selector for the lights on the Ground floor."""
    return await resolve_bulk_selector(
        client,
        {"domain": "light", "floor_ids": ["ground"]},
        action="off",
        parameters=None,
        timeout_seconds=None,
        validate_first=False,
    )


async def test_a_bulk_selector_reads_the_registries_from_the_component(
    hass: HomeAssistant, client: HomeAssistantClient, unfiltered: None
) -> None:
    with _reads(hass) as seen:
        resolution = await _select_ground_lights(client)

    assert resolution.resolved_entity_ids == ("light.lamp",)
    assert resolution.selected_area_ids == ("kitchen",)
    assert _core_lists(seen) == []
    assert _asked(seen) == ["area", "device", "floor"]


async def test_an_area_search_reads_the_registries_from_the_component(
    hass: HomeAssistant, client: HomeAssistantClient, unfiltered: None
) -> None:
    with _reads(hass) as seen:
        found = await SmartSearchTools(client=client).get_entities_by_area("Ground")

    assert list(found["areas"]) == ["kitchen"]
    assert _core_lists(seen) == []
    assert _asked(seen) == ["area", "device", "floor"]


@pytest.fixture
async def without_overview(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core no longer answers the component's ``overview`` command: under the
    ``legacy_component_fallback`` marker ``ha_get_overview`` reads the states
    and registries itself, next to the notifications and repairs it reports;
    without it the tool says to update the component."""
    monkeypatch.delitem(hass.data["websocket_api"], "ha_mcp_tools/overview")
    for domain in ("persistent_notification", "repairs"):
        assert await async_setup_component(hass, domain, {})


@pytest.mark.legacy_component_fallback
async def test_the_overview_of_a_component_without_its_overview_command_reads_the_registries_from_it(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    unfiltered: None,
    without_overview: None,
) -> None:
    tools = SearchTools(client, SmartSearchTools(client=client))

    with _reads(hass) as seen:
        overview = await tools.ha_get_overview()

    assert overview["success"] is True
    assert overview["area_analysis"] == {"kitchen": {"count": 1}}
    assert _core_lists(seen) == []
    assert _asked(seen) == ["area", "device"]


@pytest.fixture
def without_search(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    """Core no longer answers the component's ``search`` command: under the
    ``legacy_component_fallback`` marker ``ha_search`` reads the states and
    registries itself; without it the tool says to update the component."""
    monkeypatch.delitem(hass.data["websocket_api"], "ha_mcp_tools/search")


@pytest.mark.legacy_component_fallback
async def test_a_search_for_names_reads_the_registries_from_the_component(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    unfiltered: None,
    without_search: None,
) -> None:
    """The names and the devices come from the component."""
    tools = SearchTools(client, SmartSearchTools(client=client))

    with _reads(hass) as seen:
        found = await tools.ha_search(
            query="lamp", result_fields=["area", "floor", "labels"]
        )

    (row,) = found["entities"]
    assert (row["area"], row["floor"], row["labels"]) == (
        "Kitchen",
        "Ground",
        ["Bright"],
    )
    assert _core_lists(seen) == []
    assert _asked(seen) == ["area", "device", "floor", "label"]


@pytest.fixture
def lighting(category_registry: cr.CategoryRegistry) -> cr.CategoryEntry:
    return category_registry.async_create(scope="automation", name="Lighting")


async def test_categories_are_read_from_the_component(
    hass: HomeAssistant, client: HomeAssistantClient, lighting: cr.CategoryEntry
) -> None:
    with received(hass, _CATEGORIES, WS_REGISTRIES) as seen:
        listed = await CategoryTools(client).ha_config_get_category("automation")

    assert [row["category_id"] for row in listed["categories"]] == [
        lighting.category_id
    ]
    assert seen[_CATEGORIES] == []
    assert [msg["category_scopes"] for msg in seen[WS_REGISTRIES]] == [["automation"]]


async def test_the_category_check_before_an_assignment_asks_the_component(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    lighting: cr.CategoryEntry,
) -> None:
    result: dict[str, Any] = {}

    with received(hass, _CATEGORIES, WS_REGISTRIES) as seen:
        await apply_entity_category(
            client, "light.lamp", lighting.category_id, "automation", result
        )

    assert result == {"category": lighting.category_id}
    entry = entity_registry.async_get("light.lamp")
    assert entry is not None
    assert entry.categories == {"automation": lighting.category_id}
    assert seen[_CATEGORIES] == []
    assert [msg["category_scopes"] for msg in seen[WS_REGISTRIES]] == [["automation"]]
