"""The standalone config of a blueprint automation or script, for
``ha_mcp_tools/blueprint_take_control``.

Core renders a blueprint item when it loads it: the blueprint with the item's
inputs, under what the item sets itself (``BlueprintInputs.async_substitute``).
This command has Core render the stored config the same way, so the config
that replaces the blueprint link is the one Core has been running. Core's
``blueprint/substitute`` takes only a path and inputs, and so leaves out what
the item sets itself.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def _blueprint_take_control(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    from homeassistant.components.blueprint import DOMAIN

    # Core's blueprint/substitute, asked first, refuses a domain without blueprints.
    inputs = await hass.data[DOMAIN][msg["domain"]].async_inputs_from_config(
        msg["config"]
    )
    return {"config": inputs.async_substitute()}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="blueprint_take_control",
        schema={
            vol.Required("domain"): str,
            vol.Required("config"): dict,
        },
        handler=_blueprint_take_control,
    ),
)
