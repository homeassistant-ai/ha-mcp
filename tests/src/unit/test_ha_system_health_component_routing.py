"""``ha_get_system_health``'s dead entities through the component's snapshot.

Without the component, ``dead_entities`` reads the states, the entity registry
and the config entries from Core, each at a different instant. When the
component advertises ``system_snapshot``, one ``ha_mcp_tools/system_snapshot``
read serves all three. Any miss or failure of that read sends the section back
to its own reads. ``zwave_network`` takes its entry from the component's
``config_entries`` read instead. Repairs always come from Core's
``repairs/list_issues``.

Core here holds a Z-Wave config entry, a live entity, a stale restored one
and an orphan whose config entry is gone. The orphan is what Core loads from
storage after a restart, so the registries are loaded from stored data.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import category_registry as cr
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.tools import tools_system
from ha_mcp.tools.component_api import get_component_caps, invalidate_caps
from ha_mcp.tools.tools_system import WS_SYSTEM_SNAPSHOT, SystemTools

from ._component_frames import dropped, held, observed, pooled

ENTRIES = "config_entries/get"
REGISTRY = "config/entity_registry/list"
ORPHAN = "sensor.orphan"


def _stored(key: str, data: dict[str, Any]) -> dict[str, Any]:
    """A storage file at version 1.1; Core migrates it to the current one."""
    return {"version": 1, "minor_version": 1, "key": key, "data": data}


@pytest.fixture
def load_registries() -> bool:
    """``registries`` has Core load them, from what it stored before a restart."""
    return False


@pytest.fixture
async def registries(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    hass_storage[er.STORAGE_KEY] = _stored(
        er.STORAGE_KEY,
        {
            "entities": [
                {
                    "entity_id": ORPHAN,
                    "platform": "zwave_js",
                    "unique_id": "zw-orphan",
                    "config_entry_id": "removed-entry",
                }
            ]
        },
    )
    dr.async_setup(hass)
    await ar.async_load(hass)
    await cr.async_load(hass)
    await dr.async_load(hass)
    await er.async_load(hass)
    await fr.async_load(hass)
    await ir.async_load(hass)
    await lr.async_load(hass)


@pytest.fixture
async def client(
    registries: None, hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    for domain in ("config", "system_health"):
        assert await async_setup_component(hass, domain, {})
    return component_core_client


@pytest.fixture
async def stale(hass: HomeAssistant, client: HomeAssistantClient) -> str:
    """The stale restored entity, beside a live one, in a home with Z-Wave."""
    zwave = MockConfigEntry(domain="zwave_js", title="Z-Wave JS")
    # Neither is set up: the sections read only the entries themselves.
    matter = MockConfigEntry(domain="matter", title="Matter Hub")
    zwave.add_to_hass(hass)
    matter.add_to_hass(hass)
    registry = er.async_get(hass)
    battery = registry.async_get_or_create(
        "sensor", "zwave_js", "zw-1", config_entry=zwave
    )
    restored = registry.async_get_or_create(
        "light", "matter", "matter-1", config_entry=matter
    )
    hass.states.async_set(battery.entity_id, "100", {"friendly_name": "Battery"})
    # What Core writes for a registry entity no integration has set up.
    hass.states.async_set(restored.entity_id, "unavailable", {"restored": True})
    return restored.entity_id


class Reads(NamedTuple):
    """What Core received meanwhile, and the REST states spy."""

    frames: dict[str, list[dict[str, Any]]]
    states: AsyncMock

    def counts(self) -> dict[str, int]:
        return {
            **{command: len(msgs) for command, msgs in self.frames.items()},
            "get_states": self.states.await_count,
        }


@contextmanager
def _reads(hass: HomeAssistant, client: HomeAssistantClient) -> Iterator[Reads]:
    with ExitStack() as stack:
        frames = {
            command: stack.enter_context(observed(hass, command))
            for command in (WS_SYSTEM_SNAPSHOT, ENTRIES, REGISTRY)
        }
        states = stack.enter_context(
            patch.object(client, "get_states", AsyncMock(wraps=client.get_states))
        )
        yield Reads(frames, states)


def _orphans(resp: dict[str, Any]) -> set[str]:
    items = resp["dead_entities"]["config_entry_orphans"]["items"]
    return {item["entity_id"] for item in items}


# --- the snapshot and Core's own reads agree ----------------------------------


@pytest.mark.legacy_component_fallback
async def test_the_snapshot_and_cores_own_reads_give_the_same_sections(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    stale: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A field the snapshot carries differently from Core's own reads would
    change this section for every install with the component."""
    tools = SystemTools(client)
    with monkeypatch.context() as without:
        # Core no longer answers the snapshot: with the setting on (this
        # test's marker), each section reads Core itself.
        without.delitem(hass.data["websocket_api"], WS_SYSTEM_SNAPSHOT)
        core = await tools.ha_get_system_health(include="dead_entities")
    invalidate_caps(client)

    with observed(hass, WS_SYSTEM_SNAPSHOT) as frames:
        snapshot = await tools.ha_get_system_health(include="dead_entities")

    assert len(frames) == 1
    assert snapshot["dead_entities"] == core["dead_entities"]
    assert _orphans(snapshot) == {ORPHAN}
    stale_items = snapshot["dead_entities"]["stale_restored"]["items"]
    assert {item["entity_id"] for item in stale_items} == {stale}


# --- routing -----------------------------------------------------------------


async def test_one_snapshot_replaces_every_read_it_covers(
    hass: HomeAssistant, client: HomeAssistantClient, stale: str
) -> None:
    with _reads(hass, client) as reads:
        resp = await SystemTools(client).ha_get_system_health(include="dead_entities")

    assert reads.counts() == {
        WS_SYSTEM_SNAPSHOT: 1,
        ENTRIES: 0,
        REGISTRY: 0,
        "get_states": 0,
    }
    assert _orphans(resp) == {ORPHAN}


async def test_zwave_reads_its_entry_without_the_snapshot(
    hass: HomeAssistant, client: HomeAssistantClient, stale: str
) -> None:
    """The snapshot's states and entity registry are the large slices; Z-Wave
    needs only its entry, which the component's ``config_entries`` read gives."""
    with observed(hass, WS_SYSTEM_SNAPSHOT) as frames:
        resp = await SystemTools(client).ha_get_system_health(include="zwave_network")

    assert frames == []
    assert resp["zwave_network"]["config_entry"]["domain"] == "zwave_js"


@pytest.mark.legacy_component_fallback
async def test_a_downgraded_component_sends_the_section_to_core(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    stale: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await get_component_caps(client) is not None
    monkeypatch.delitem(hass.data[websocket_api.DOMAIN], WS_SYSTEM_SNAPSHOT)

    with (
        patch.object(tools_system, "invalidate_caps", wraps=invalidate_caps) as drop,
        observed(hass, ENTRIES) as entries,
    ):
        resp = await SystemTools(client).ha_get_system_health(include="dead_entities")

    assert len(entries) == 1
    assert _orphans(resp) == {ORPHAN}
    drop.assert_called_once_with(client)


@pytest.mark.legacy_component_fallback
async def test_an_unanswered_snapshot_sends_the_section_to_core_and_keeps_the_component(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    stale: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with (
        patch.object(tools_system, "invalidate_caps", wraps=invalidate_caps) as drop,
        observed(hass, ENTRIES) as entries,
    ):
        async with held(hass, WS_SYSTEM_SNAPSHOT, monkeypatch):
            resp = await SystemTools(client).ha_get_system_health(
                include="dead_entities"
            )

    assert len(entries) == 1
    assert _orphans(resp) == {ORPHAN}
    drop.assert_not_called()


@pytest.mark.legacy_component_fallback
async def test_a_snapshot_whose_socket_drops_sends_the_section_to_core(
    hass: HomeAssistant, client: HomeAssistantClient, stale: str
) -> None:
    """Dead entities read Core over their own connections, so a dropped pooled
    socket costs the snapshot, not the section."""
    assert await get_component_caps(client) is not None
    socket = await pooled(client)

    with (
        patch.object(tools_system, "invalidate_caps", wraps=invalidate_caps) as drop,
        observed(hass, ENTRIES) as entries,
        dropped(hass, WS_SYSTEM_SNAPSHOT, socket),
    ):
        resp = await SystemTools(client).ha_get_system_health(include="dead_entities")

    assert len(entries) == 1
    assert _orphans(resp) == {ORPHAN}
    drop.assert_not_called()


@pytest.mark.legacy_component_fallback
async def test_a_snapshot_with_no_socket_sends_the_section_to_core(
    hass: HomeAssistant, client: HomeAssistantClient, stale: str
) -> None:
    with (
        patch.object(tools_system, "invalidate_caps", wraps=invalidate_caps) as drop,
        patch.object(
            tools_system,
            "get_websocket_client",
            AsyncMock(side_effect=HomeAssistantConnectionError("Failed to connect")),
        ),
        observed(hass, ENTRIES) as entries,
    ):
        resp = await SystemTools(client).ha_get_system_health(include="dead_entities")

    assert len(entries) == 1
    assert _orphans(resp) == {ORPHAN}
    drop.assert_not_called()
