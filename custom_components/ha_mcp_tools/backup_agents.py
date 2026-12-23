"""The backup locations Home Assistant picks itself.

``ha_mcp_tools/backup_default_agent`` answers the location a backup goes to
when none is configured. On a Supervisor installation Core's hassio
integration reads it from Supervisor's default backup mount
(``_default_agent`` in ``hassio/backup.py``, where the backup Core makes
before an update goes); elsewhere it is the one local agent Core's own
backup writer writes to.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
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


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="backup_default_agent", schema={}, handler=_default_agent),
)
