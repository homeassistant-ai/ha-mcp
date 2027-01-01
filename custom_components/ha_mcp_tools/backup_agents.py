"""The backup locations Home Assistant picks itself.

``ha_mcp_tools/backup_default_agent`` answers the location a backup goes to
when none is configured. On a Supervisor installation Core's hassio
integration picks it (``_default_agent`` in ``hassio/backup.py``):
Supervisor's default backup mount, else local storage. Elsewhere it is the
one local agent Core's own backup writer writes to.

``ha_mcp_tools/backup_restore_agent`` answers which of the locations holding
a backup a restore reads it from: the first one Home Assistant restores from
where it is. Its backup writer downloads a backup from any other location
first: Supervisor's from a location that is not its own, Core's from one that
is not local storage.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.helpers.hassio import is_hassio

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def _default_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if not is_hassio(hass):
        from homeassistant.components.backup.manager import CoreBackupReaderWriter

        return {"agent_id": CoreBackupReaderWriter._local_agent_id}
    from homeassistant.components.hassio import get_supervisor_client
    from homeassistant.components.hassio.backup import _default_agent as core_default

    return {"agent_id": await core_default(get_supervisor_client(hass))}


async def _restore_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    from homeassistant.components.backup import async_get_manager

    manager = async_get_manager(hass)
    if is_hassio(hass):
        from homeassistant.components.hassio.const import DOMAIN as HASSIO

        in_place = {
            agent_id
            for agent_id, agent in manager.backup_agents.items()
            if agent.domain == HASSIO
        }
    else:
        in_place = set(manager.local_backup_agents)
    agent_ids: list[str] = msg["agent_ids"]
    return {"agent_id": next((a for a in agent_ids if a in in_place), agent_ids[0])}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="backup_default_agent", schema={}, handler=_default_agent),
    ComponentCommand(
        name="backup_restore_agent",
        schema={vol.Required("agent_ids"): vol.All([str], vol.Length(min=1))},
        handler=_restore_agent,
    ),
)
