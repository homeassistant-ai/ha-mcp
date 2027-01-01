"""The standalone config of a blueprint automation or script, for
``ha_mcp_tools/blueprint_take_control``.

Before Core saves an automation or a script it checks the config with the
domain's ``async_validate_config_item``, which renders a blueprint item as
Core's loader does: the blueprint with the item's inputs, under what the item
sets itself. The rendering is that check's ``raw_config``, which this command
answers. Core's ``blueprint/substitute`` takes only a path and inputs, and so
leaves out what the item sets itself. Core's ``automation/config`` and
``script/config`` send the same rendering for an item Core has loaded. This
command renders the stored item itself, so one Core cannot render gets Core's
refusal.
"""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def _blueprint_take_control(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    from homeassistant.loader import async_get_integration

    integration = await async_get_integration(hass, msg["domain"])
    core = await integration.async_get_platform("config")
    # Core's validators change the dict they are given.
    checked = await core.async_validate_config_item(
        hass, msg["key"], copy.deepcopy(msg["config"])
    )
    return {"config": checked.raw_config}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="blueprint_take_control",
        schema={
            vol.Required("domain"): str,
            # The item's key in the domain's config file.
            vol.Required("key"): str,
            vol.Required("config"): dict,
        },
        handler=_blueprint_take_control,
    ),
)
