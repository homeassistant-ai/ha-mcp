"""Config flow: one empty step creates the entry."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult

from .const import DEVICE_PATH, DOMAIN, ZHA_DOMAIN


class ZhaEmulatedConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up the emulated Zigbee network."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Submit once to create the entry."""
        for zha_entry in self.hass.config_entries.async_entries(ZHA_DOMAIN):
            if zha_entry.data.get("device", {}).get("path") != DEVICE_PATH:
                return self.async_abort(reason="real_radio_configured")
        if user_input is not None:
            return self.async_create_entry(title="Emulated Zigbee network", data={})
        return self.async_show_form(step_id="user")
