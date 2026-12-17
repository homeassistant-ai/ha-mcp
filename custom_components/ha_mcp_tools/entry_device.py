"""The device each HA-MCP config entry is listed under in Home Assistant."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .const import COMPONENT_VERSION, DOMAIN, TOOLS_ENTRY_TITLE
from .store_records import async_schedule_store_records_check

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The tools device's version entity (#3385).
_TOOLS_PLATFORMS = [Platform.SENSOR]


async def async_installed_version(hass: HomeAssistant) -> str:
    """The manifest's version, or the compiled-in one when it cannot be read.

    Same source as the options-form version line; a manifest hiccup never
    breaks setup.
    """
    try:
        integration = await async_get_integration(hass, DOMAIN)
        if integration.version is None:
            # A manifest without a version reads as None rather than raising,
            # and ``str()`` would put the literal "None" on the device.
            raise ValueError("the manifest carries no version")
        return str(integration.version)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug(
            "Could not read the component version, using the compiled-in %s: %s",
            COMPONENT_VERSION,
            err,
        )
        return COMPONENT_VERSION


async def async_register_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, *, name: str, model: str
) -> None:
    """Create or refresh the entry's device, versioned from the manifest.

    Tied to the config entry, so Home Assistant removes the device with it.
    """
    async_schedule_store_records_check(hass)
    version = await async_installed_version(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name=name,
        manufacturer="homeassistant-ai",
        model=model,
        sw_version=version,
        configuration_url="https://github.com/homeassistant-ai/ha-mcp",
    )


async def async_set_up_tools_device(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Register the File & YAML Tools device and add its version entity."""
    await async_register_entry_device(
        hass, entry, name=TOOLS_ENTRY_TITLE, model="File & YAML editing services"
    )
    await hass.config_entries.async_forward_entry_setups(entry, _TOOLS_PLATFORMS)


async def async_unload_tools_device(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload the File & YAML Tools device's entities."""
    return await hass.config_entries.async_unload_platforms(entry, _TOOLS_PLATFORMS)
