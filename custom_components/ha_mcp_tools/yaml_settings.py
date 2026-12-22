"""Whether Core loaded general settings from YAML, for
``ha_mcp_tools/yaml_settings``.

Core sets ``config_source`` to ``yaml`` when the ``homeassistant:`` section it
loads holds a general setting, and to ``storage`` at the next update, although
its next load applies the YAML values again. So ``yaml`` is remembered until
Core reloads the section. A reload announces only its call: an update made
after it and before the next question here hides that it loaded YAML settings.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from homeassistant.const import ATTR_DOMAIN, ATTR_SERVICE, EVENT_CALL_SERVICE
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import callback
from homeassistant.core_config import ConfigSource

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import Event, HomeAssistant

_FROM_YAML = "ha_mcp_tools_yaml_settings"


@callback
def _is_core_reload(data: Mapping[str, Any]) -> bool:
    return (
        data.get(ATTR_DOMAIN) == HOMEASSISTANT_DOMAIN
        and data.get(ATTR_SERVICE) == "reload_core_config"
    )


@callback
def async_follow_reloads(hass: HomeAssistant) -> None:
    """Remember what Core loaded. Like the commands, this lasts until a restart."""
    if _FROM_YAML in hass.data:
        return
    hass.data[_FROM_YAML] = hass.config.config_source is ConfigSource.YAML

    @callback
    def forget(_event: Event) -> None:
        hass.data[_FROM_YAML] = False

    hass.bus.async_listen(EVENT_CALL_SERVICE, forget, event_filter=_is_core_reload)


async def _yaml_settings(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if hass.config.config_source is ConfigSource.YAML:
        hass.data[_FROM_YAML] = True
    return {"from_yaml": hass.data[_FROM_YAML]}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="yaml_settings", schema={}, handler=_yaml_settings),
)
