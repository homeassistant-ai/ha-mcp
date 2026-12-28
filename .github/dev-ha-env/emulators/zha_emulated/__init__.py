"""Core's ``zha`` integration on an in-memory Zigbee radio (development only).

Setting the entry up puts the emulated radio where bellows would open the
emulated device path, then has Core's ``zha`` config entry for that path set up
on it, creating the entry the first time.
"""

from __future__ import annotations

import copy
import importlib
import logging
from types import MappingProxyType

from homeassistant.config_entries import (
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.requirements import async_get_integration_with_requirements

from .const import (
    DEVICE_PATH,
    ZHA_DOMAIN,
    ZHA_ENTRY_DATA,
    ZHA_ENTRY_MINOR_VERSION,
    ZHA_ENTRY_VERSION,
)

_LOGGER = logging.getLogger(__name__)


def _zha_entries(hass: HomeAssistant) -> tuple[list[ConfigEntry], list[ConfigEntry]]:
    """ZHA's entries on the emulated path, and on any other radio."""
    ours, others = [], []
    for entry in hass.config_entries.async_entries(ZHA_DOMAIN):
        path = entry.data.get("device", {}).get("path")
        (ours if path == DEVICE_PATH else others).append(entry)
    return ours, others


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Put the emulated radio in place and have ZHA set up on it."""
    ours, others = _zha_entries(hass)
    if others:
        raise ConfigEntryError("ZHA is already set up with a real radio")

    # ZHA's requirements (zigpy, bellows, zha) before anything imports them; not a
    # manifest dependency, which would set ZHA's entry up before this one at start.
    await async_get_integration_with_requirements(hass, ZHA_DOMAIN)
    radio = await hass.async_add_import_executor_job(
        importlib.import_module, f"{__package__}.radio"
    )
    radio.install()
    entry.async_on_unload(radio.uninstall)

    if not ours:
        zha_entry = ConfigEntry(
            data=copy.deepcopy(ZHA_ENTRY_DATA),
            discovery_keys=MappingProxyType({}),
            domain=ZHA_DOMAIN,
            minor_version=ZHA_ENTRY_MINOR_VERSION,
            options={},
            source=SOURCE_USER,
            subentries_data=None,
            title="Emulated Zigbee radio",
            unique_id=None,
            version=ZHA_ENTRY_VERSION,
        )
        hass.async_create_task(
            hass.config_entries.async_add(zha_entry), "zha_emulated add zha entry"
        )
    else:
        hass.async_create_task(
            _async_load_zha(hass, ours[0]), "zha_emulated load zha entry"
        )
    return True


async def _async_load_zha(hass: HomeAssistant, zha_entry: ConfigEntry) -> None:
    """Set ZHA's entry up on the emulated radio unless it already runs on it."""
    # A setup already under way (ZHA starting alongside this entry) finishes first.
    async with zha_entry.setup_lock:
        pass
    if zha_entry.state is ConfigEntryState.LOADED:
        return
    _LOGGER.debug("Setting ZHA up on the emulated radio (was %s)", zha_entry.state)
    await hass.config_entries.async_reload(zha_entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload ZHA's emulated entry: its radio goes with this one."""
    ours, _ = _zha_entries(hass)
    for zha_entry in ours:
        # A setup under way would finish on the radio this unload removes.
        async with zha_entry.setup_lock:
            pass
        if zha_entry.state is ConfigEntryState.LOADED and not (
            await hass.config_entries.async_unload(zha_entry.entry_id)
        ):
            return False
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove ZHA's emulated entry with this one."""
    ours, _ = _zha_entries(hass)
    for zha_entry in ours:
        await hass.config_entries.async_remove(zha_entry.entry_id)
