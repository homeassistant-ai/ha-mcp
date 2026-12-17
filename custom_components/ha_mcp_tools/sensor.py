"""The File & YAML Tools device's version entity (#3385).

Without an entity the tools entry's device reads as orphaned to device-health
checks. Diagnostic, so the device page lists it apart from its controls.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.helpers.device_registry import DeviceInfo

from .const import DOMAIN
from .entry_device import async_installed_version

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddEntitiesCallback


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Add the version entity; only the tools entry forwards this platform."""
    async_add_entities(
        [ComponentVersionSensor(entry, await async_installed_version(hass))]
    )


class ComponentVersionSensor(SensorEntity):
    """The installed component version."""

    _attr_has_entity_name = True
    _attr_translation_key = "component_version"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, entry: ConfigEntry, version: str) -> None:
        self._attr_unique_id = f"{entry.entry_id}_component_version"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, entry.entry_id)})
        self._attr_native_value = version
