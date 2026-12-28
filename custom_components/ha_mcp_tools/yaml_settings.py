"""Whether Core loaded general settings from YAML, for
``ha_mcp_tools/yaml_settings``.

Core sets ``config_source`` to ``yaml`` when the ``homeassistant:`` section it
loads holds a general setting, and to ``storage`` at the next update, although
its next load applies the YAML values again. So ``yaml`` is remembered until
Core has loaded the section again. An update between that load and the next
question here hides that the load took settings from YAML.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.core_config import ConfigSource

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

# hass.data: the directory allowlist of the last load seen, and that load's
# answer. A load Core completes builds a new allowlist; an update or a reload
# that fails keeps the object.
_LAST_LOAD = "ha_mcp_tools_yaml_settings"


@callback
def loaded_from_yaml(hass: HomeAssistant) -> bool:
    """Whether Core's last load of its general settings took any from YAML."""
    allowlist = hass.config.allowlist_external_dirs
    last: tuple[set[str] | None, bool] = hass.data.get(_LAST_LOAD, (None, False))
    seen, from_yaml = last
    if hass.config.config_source is ConfigSource.YAML:
        from_yaml = True
    elif allowlist is not seen:
        from_yaml = False
    hass.data[_LAST_LOAD] = (allowlist, from_yaml)
    return from_yaml


async def _yaml_settings(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return {"from_yaml": loaded_from_yaml(hass)}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="yaml_settings", schema={}, handler=_yaml_settings),
)
