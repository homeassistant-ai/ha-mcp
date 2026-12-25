"""The backup locations Home Assistant picks itself.

``ha_mcp_tools/backup_default_agent`` answers the location a backup goes to
when none is configured. On a Supervisor installation Core's hassio
integration picks it (``_default_agent`` in ``hassio/backup.py``):
Supervisor's default backup mount, else local storage. Elsewhere it is the
one local agent Core's own backup writer writes to.

``ha_mcp_tools/backup_restore_agent`` answers which of the locations holding
a backup a restore reads it from. Only the frontend decides that, so the
installed frontend's restore dialog is shown on a page host (``page_host``) and
its Restore button is clicked: the request it would send names the location.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.hassio import is_hassio

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import unreadable
from .page_host import HostedPage, nothing_asked

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/panels/config/backup/dialogs/dialog-restore-backup.ts"
_RESTORE_JS = r"""
function __restore() {
  var button = __all(__page.shadowRoot, 'ha-button').filter(function (button) {
    return button.getAttribute('slot') === 'primaryAction'; })[0];
  if (button) __click(button);
}
function __restoreAsked() {
  return __unsent.filter(function (message) { return message.type === 'backup/restore'; })[0] || null;
}
"""


async def _default_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if not is_hassio(hass):
        from homeassistant.components.backup.manager import CoreBackupReaderWriter

        return {"agent_id": CoreBackupReaderWriter._local_agent_id}
    from homeassistant.components.hassio import get_supervisor_client
    from homeassistant.components.hassio.backup import _default_agent as core_default

    return {"agent_id": await core_default(get_supervisor_client(hass))}


def _preferred(build: FrontendBuild, agent_ids: list[str]) -> str:
    """Of ``agent_ids``, the location the restore dialog of ``build`` restores
    from; its Restore request is recorded, never sent."""
    shown = {"states": {}, "config": {"components": []}, "language": "en"}
    params = {
        "backup": {
            "backup_id": "ha-mcp",
            "agents": {agent_id: {"protected": False} for agent_id in agent_ids},
        },
        "selectedData": {
            "addons": [],
            "folders": [],
            "database_included": False,
            "homeassistant_included": True,
        },
    }
    page = HostedPage(build, _SOURCE)
    try:
        page.load(_RESTORE_JS)
        page.show("ha-dialog-restore-backup", shown, nothing_asked)
        page.call("__showAsDialog", params)
        page.settle()
        page.call("__restore")
        page.settle()
        asked = page.call("__restoreAsked")
    finally:
        page.close()
    if not asked or asked.get("agent_id") not in agent_ids:
        # The frontend changed its dialog; a component update reads it.
        raise unreadable(_SOURCE)
    agent_id: str = asked["agent_id"]
    return agent_id


async def _restore_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            agent_id = await hass.async_add_executor_job(
                _preferred, build, msg["agent_ids"]
            )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    return {"agent_id": agent_id}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="backup_default_agent", schema={}, handler=_default_agent),
    ComponentCommand(
        name="backup_restore_agent",
        schema={vol.Required("agent_ids"): vol.All([str], vol.Length(min=1))},
        handler=_restore_agent,
    ),
)
