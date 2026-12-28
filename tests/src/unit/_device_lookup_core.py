"""Core as a device lookup needs it."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component


async def set_up_device_lookup(hass: HomeAssistant) -> None:
    """Set up the integrations ``ha_get_device`` reads, which every
    installation loads: ``config`` (config entries and the registries),
    ``search`` (what uses a device) and ``device_automation`` (its triggers,
    conditions and actions)."""
    for domain in ("config", "search", "device_automation"):
        assert await async_setup_component(hass, domain, {})
