"""The dev environment's ``zha_emulated`` integration on real Home Assistant Core.

The integration (``.github/dev-ha-env/emulators/zha_emulated``) is loaded from
a temporary ``custom_components`` folder and set up through its own config
flow; it sets Core's ``zha`` up on its in-memory zigpy radio. A test drives
Core's ``light`` and ``zha`` services and reads the light's attributes through
ZHA, as a user of the dev environment does.
"""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.typing import WebSocketGenerator

_SOURCE = (
    Path(__file__).resolve().parents[4]
    / ".github"
    / "dev-ha-env"
    / "emulators"
    / "zha_emulated"
)
LIGHT = "00:11:22:33:44:55:66:77"
LIGHT_B = "00:11:22:33:44:55:66:99"
ON_OFF, LEVEL_CONTROL = 6, 8
MOVE_TO_LEVEL_WITH_ON_OFF = 4


@pytest.fixture
def emulator_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``zha_emulated`` in a custom_components folder Core finds."""
    shutil.copytree(
        _SOURCE,
        tmp_path / "custom_components" / "zha_emulated",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    monkeypatch.syspath_prepend(str(tmp_path))


@pytest.fixture
async def emulator(
    hass: HomeAssistant, emulator_installed: None, enable_custom_integrations: None
) -> AsyncIterator[ConfigEntry]:
    """``zha_emulated`` set up through its flow, with ZHA running on it."""
    flow = await hass.config_entries.flow.async_init(
        "zha_emulated", context={"source": "user"}
    )
    await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    [entry] = hass.config_entries.async_entries("zha_emulated")
    assert _zha_entry(hass).state is ConfigEntryState.LOADED
    yield entry
    # ZHA and its radio stop before Core does, as when a user removes them.
    if entry.state is ConfigEntryState.LOADED:
        await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)


def _zha_entry(hass: HomeAssistant) -> ConfigEntry:
    [entry] = hass.config_entries.async_entries("zha")
    return entry


def _light_entity(hass: HomeAssistant) -> str:
    """The light entity of the device at ``LIGHT``."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        ("zha", LIGHT), _zha_entry(hass).entry_id
    )
    assert device is not None
    return next(
        e.entity_id
        for e in er.async_entries_for_device(er.async_get(hass), device.id)
        if e.domain == "light"
    )


async def _read(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, cluster_id: int
) -> Any:
    """Attribute 0 of one of the light's clusters, read from the device by ZHA."""
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id(
        {
            "type": "zha/devices/clusters/attributes/value",
            "ieee": LIGHT,
            "endpoint_id": 1,
            "cluster_id": cluster_id,
            "cluster_type": "in",
            "attribute": 0,
        }
    )
    reply = await ws.receive_json()
    assert reply["success"], reply
    return reply["result"]


@pytest.mark.parametrize("expected_lingering_tasks", [True])  # usb's watcher
async def test_a_light_turned_off_with_a_transition_reads_off(
    hass: HomeAssistant,
    emulator: ConfigEntry,
    hass_ws_client: WebSocketGenerator,
    expected_lingering_tasks: bool,
) -> None:
    """ZHA turns a light off with a transition by moving it to level 0 with On/Off."""
    light = _light_entity(hass)
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": light, "brightness": 200}, blocking=True
    )
    await hass.services.async_call(
        "light", "turn_off", {"entity_id": light, "transition": 1}, blocking=True
    )
    await hass.async_block_till_done()

    assert await _read(hass, hass_ws_client, ON_OFF) == "Bool.false"


@pytest.mark.parametrize("expected_lingering_tasks", [True])  # usb's watcher
async def test_a_group_command_dimming_to_off_reaches_the_member(
    hass: HomeAssistant,
    emulator: ConfigEntry,
    hass_ws_client: WebSocketGenerator,
    expected_lingering_tasks: bool,
) -> None:
    """ZHA's group command service fails when a member's report cannot be built."""
    await hass.services.async_call(
        "light", "turn_on", {"entity_id": _light_entity(hass)}, blocking=True
    )
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id(
        {
            "type": "zha/group/add",
            "group_name": "Emulated group",
            "members": [{"ieee": LIGHT, "endpoint_id": 1}],
        }
    )
    added = await ws.receive_json()
    assert added["success"], added
    await hass.async_block_till_done()

    await hass.services.async_call(
        "zha",
        "issue_zigbee_group_command",
        {
            "group": added["result"]["group_id"],
            "cluster_id": LEVEL_CONTROL,
            "cluster_type": "in",
            "command": MOVE_TO_LEVEL_WITH_ON_OFF,
            "args": [0, 1],
        },
        blocking=True,
    )
    await hass.async_block_till_done()

    assert await _read(hass, hass_ws_client, ON_OFF) == "Bool.false"


@pytest.mark.parametrize("expected_lingering_tasks", [True])  # usb's watcher
async def test_a_group_of_the_two_lights_gets_a_device_without_a_zigbee_address(
    hass: HomeAssistant,
    emulator: ConfigEntry,
    hass_ws_client: WebSocketGenerator,
    expected_lingering_tasks: bool,
) -> None:
    """ZHA registers a device for a group of two lights. Its identifier names
    the group, not an IEEE address, and it has no ``zigbee`` connection."""
    ws = await hass_ws_client(hass)
    await ws.send_json_auto_id(
        {
            "type": "zha/group/add",
            "group_name": "Both lights",
            "members": [
                {"ieee": LIGHT, "endpoint_id": 1},
                {"ieee": LIGHT_B, "endpoint_id": 1},
            ],
        }
    )
    added = await ws.receive_json()
    assert added["success"], added
    await hass.async_block_till_done()

    groups = [
        device
        for device in dr.async_entries_for_config_entry(
            dr.async_get(hass), _zha_entry(hass).entry_id
        )
        if not device.connections
    ]
    [group] = groups
    [(domain, identifier)] = group.identifiers
    assert domain == "zha"
    assert identifier.endswith(f"_group_0x{added['result']['group_id']:04x}")


@pytest.mark.parametrize("expected_lingering_tasks", [True])  # usb's watcher
async def test_disabling_the_emulator_while_zha_starts_leaves_zha_unloaded(
    hass: HomeAssistant, emulator: ConfigEntry, expected_lingering_tasks: bool
) -> None:
    """A ZHA setup still running on the emulated radio must not outlive it."""
    zha = _zha_entry(hass)
    await hass.config_entries.async_set_disabled_by(
        emulator.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert zha.state is ConfigEntryState.NOT_LOADED

    setting_up = asyncio.Event()

    def note_state() -> None:
        if zha.state is ConfigEntryState.SETUP_IN_PROGRESS:
            setting_up.set()

    stop_noting = zha.async_on_state_change(note_state)
    await hass.config_entries.async_set_disabled_by(emulator.entry_id, None)
    async with asyncio.timeout(10):
        await setting_up.wait()
    stop_noting()
    await hass.config_entries.async_set_disabled_by(
        emulator.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()

    assert zha.state is ConfigEntryState.NOT_LOADED
