"""The backup locations Home Assistant picks itself.

``ha_mcp_tools/backup_default_agent`` answers the location a backup goes to
when none is configured. On a Supervisor installation Core's hassio
integration picks it (``_default_agent`` in ``hassio/backup.py``):
Supervisor's default backup mount, else local storage. Elsewhere it is the
one local agent Core's own backup writer writes to.

``ha_mcp_tools/backup_restore_agent`` answers which of the locations holding
a backup a restore reads it from. Only the frontend decides that
(``getPreferredAgentForDownload`` in ``src/data/backup.ts``, which its restore
dialog calls), so the installed frontend's own function runs here.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.hassio import is_hassio

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import _export_map

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/data/backup.ts"
_NOT_FOUND = "The installed frontend's choice of a backup location was not found"


async def _default_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if not is_hassio(hass):
        from homeassistant.components.backup.manager import CoreBackupReaderWriter

        return {"agent_id": CoreBackupReaderWriter._local_agent_id}
    from homeassistant.components.hassio import get_supervisor_client
    from homeassistant.components.hassio.backup import _default_agent as core_default

    return {"agent_id": await core_default(get_supervisor_client(hass))}


def _is_preferred_agent(code: str) -> bool:
    """The export that looks a local agent up, then a network mount, and
    otherwise takes the first: the only one with two lookups."""
    return code.count(".find(") == 2 and "[0]" in code


def _preferred(build: FrontendBuild, agent_ids: list[str]) -> Any:
    module_id = build.module_at(_SOURCE)
    name = build.export_where(module_id, _is_preferred_agent) if module_id else None
    if module_id is None or name is None:
        # The frontend changed its layout; a component update reads it.
        raise HomeAssistantError(_NOT_FOUND)
    # The module's factory needs an import the reader cannot resolve, so the
    # function runs alone. Its lookups read the module's string constants (the
    # local agents' ids), named here so the reader binds them too.
    definitions = build.export_definitions(module_id)
    constants = [
        local
        for exported, local in _export_map(build.module_body(module_id)).items()
        if definitions.get(exported, "").startswith('"')
    ]
    expr = f"({','.join([*constants, definitions[name]])})"
    return build.run_expression(module_id, expr, agent_ids)


async def _restore_agent(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        agent_id = await hass.async_add_executor_job(
            _preferred, build, msg["agent_ids"]
        )
    return {"agent_id": agent_id}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(name="backup_default_agent", schema={}, handler=_default_agent),
    ComponentCommand(
        name="backup_restore_agent",
        schema={vol.Required("agent_ids"): vol.All([str], vol.Length(min=1))},
        handler=_restore_agent,
    ),
)
