"""The helpers Settings > Helpers lists, by the installed frontend's own page.

The page decides which entities are helpers and which it can edit. It is shown
on a page of that frontend (``page_host``) with Core answering what it asks, and
the rows are those it hands its table.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from . import card_definitions as cd
from .component_command import ComponentCommand
from .overview_insights import frontend_sources
from .page_host import CoreAnswers, HostedPage, core_answers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/panels/config/helpers/ha-config-helpers.ts"


def _rows(
    build: FrontendBuild, answers: CoreAnswers, shown: dict[str, Any]
) -> list[dict[str, Any]]:
    page = HostedPage(build, _SOURCE)
    try:
        route = {"prefix": "/config", "path": ""}
        page.show("ha-config-helpers", shown, answers, route=route)
        listed = page.handed("hass-tabs-subpage-data-table", "data")
    finally:
        page.close()
    states = shown["states"]
    # A row without an entity is a config entry that has none.
    return [
        {
            "entity_id": row["id"],
            "name": states[row["id"]]["attributes"].get("friendly_name"),
            "config_entry": bool(row.get("configEntry")),
            "editable": bool(row.get("editable")),
            "type": row["type"],
        }
        for row in listed
        if row["id"] in states
    ]


async def _helper_page_rows(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        shown = {
            **frontend_sources(hass, set(hass.states.async_entity_ids())),
            "config": hass.config.as_dict(),
            "language": hass.config.language,
        }
        answers = await core_answers(hass, msg["ha_mcp_context"])
        try:
            rows = await hass.async_add_executor_job(_rows, build, answers, shown)
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            answers.close()
    return {"rows": rows}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="helper_page_rows",
        schema={},
        handler=_helper_page_rows,
    ),
)
