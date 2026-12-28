"""Core's theme name for "no theme", for ``ha_mcp_tools/theme_values``.

``frontend.set_theme`` takes ``VALUE_NO_THEME`` beside the installed themes,
but neither ``frontend/get_themes`` nor the service's description names it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components import frontend

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def _theme_values(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return {"value_no_theme": frontend.VALUE_NO_THEME}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="theme_values", schema={}, handler=_theme_values),
)
