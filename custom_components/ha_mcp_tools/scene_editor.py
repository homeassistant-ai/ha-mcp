"""The scene editor's ignored domains, for ``ha_mcp_tools/scene_ignored_domains``.

The scene editor leaves entities of these domains out of a picked device's
entities and out of its entity picker. The list exists only in the frontend
(``SCENE_IGNORED_DOMAINS`` in ``src/data/scene.ts``), so it is read from the
installed build: that file's module exports exactly one array, this one.
Anything else refuses the command rather than guess.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from . import card_definitions as cd
from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/data/scene.ts"


def read_ignored_domains(build: FrontendBuild) -> list[str] | None:
    """``SCENE_IGNORED_DOMAINS`` of ``build``, or ``None`` unless the module
    of its source file exports exactly one array."""
    module_id = build.module_at(_SOURCE)
    if module_id is None:
        return None
    name = build.export_where(module_id, lambda d: d.startswith("["))
    if name is None:
        return None
    domains: list[str] = build.run_export(module_id, name)
    return domains


async def _scene_ignored_domains(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        domains = await hass.async_add_executor_job(read_ignored_domains, build)
    if domains is None:
        # A refused read is a missing component to the server: an update
        # that reads the frontend's new layout is the fix.
        raise HomeAssistantError(
            "The installed frontend holds no single list of the scene "
            "editor's ignored domains"
        )
    return {"domains": domains}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="scene_ignored_domains",
        schema={},
        handler=_scene_ignored_domains,
    ),
)
