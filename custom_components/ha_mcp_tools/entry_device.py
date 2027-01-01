"""The device each HA-MCP config entry is listed under in Home Assistant."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import async_get_integration

from .const import COMPONENT_VERSION, DOMAIN, TOOLS_ENTRY_TITLE
from .runtime_holders import async_release_runtimes
from .store_records import async_schedule_store_records_check

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The tools device's version entity (#3385).
_TOOLS_PLATFORMS = [Platform.SENSOR]


async def async_installed_version(hass: HomeAssistant) -> str:
    """The manifest's version, or the compiled-in COMPONENT_VERSION when it
    cannot be read, so a manifest hiccup never breaks setup."""
    try:
        integration = await async_get_integration(hass, DOMAIN)
        if integration.version is None:
            # A manifest without a version reads as None rather than raising,
            # and ``str()`` would report the literal "None".
            raise ValueError("the manifest carries no version")
        return str(integration.version)
    except Exception:
        _LOGGER.debug(
            "Could not read the component version, using the compiled-in %s",
            COMPONENT_VERSION,
            exc_info=True,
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
    """Unload the File & YAML Tools device's entities, and close the QuickJS
    runtimes no call is using; both entries share them."""
    await async_release_runtimes(hass)
    return await hass.config_entries.async_unload_platforms(entry, _TOOLS_PLATFORMS)
