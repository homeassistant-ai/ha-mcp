"""Config entry health, for ``ha_mcp_tools/config_entry_health``.

From Home Assistant 2026.12 an integration entry's health dialog rates its
state, its enabled entities that are unavailable, its Repairs issues, its log
errors and warnings, the flows that need attention and its setup time. Only
the frontend computes that (``src/data/config_entry_health.ts``), so the
installed frontend's own function runs here. The Repairs issues, system log,
flows in progress and setup times arrive as Core's WebSocket commands return
them and go through the frontend's own fetch helpers; the entry, its entity registry rows, their states and the integration's
loggers are read here, serialized as Core serializes them.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_bytes
from homeassistant.loader import IntegrationNotFound, async_get_integration

from . import card_definitions as cd

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

WS_CONFIG_ENTRY_HEALTH = "ha_mcp_tools/config_entry_health"
CAPABILITY = "config_entry_health"
# The module that holds the health function: its attention sources and its
# entry state ratings. The function is the export that reads Repairs issues.
_MARKERS = ('["reauth","reconfigure"]', 'migration_error:"error"')
# The dialog's inputs that Core's WebSocket API serves, each read through the
# frontend's own fetch helper for that command (it lowercases log levels, for
# one), as the dialog reads them.
_FETCHED = {
    "issues": "repairs/list_issues",
    "log": "system_log/list",
    "flows": "config_entries/flow/progress",
    "setups": "integration/setup_info",
}
_NOT_FOUND = "The installed frontend's config entry health was not found"


def _export_with(build: FrontendBuild, module_id: str | None, marker: str) -> str:
    """The one export of ``module_id`` whose code holds ``marker``."""
    names = (
        [n for n, d in build.export_definitions(module_id).items() if marker in d]
        if module_id
        else []
    )
    if len(names) != 1:
        # The frontend changed its layout; a component update reads it.
        raise HomeAssistantError(_NOT_FOUND)
    return names[0]


def _fetched(build: FrontendBuild, replies: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for key, command in _FETCHED.items():
        marker = f'type:"{command}"'
        module_id = build.module_containing(marker)
        helper = _export_with(build, module_id, marker)
        out[key] = build.run_fetch(str(module_id), helper, replies[key])
    out["issues"] = out["issues"]["issues"]
    return out


def _rate(
    build: FrontendBuild, entries: list[dict[str, Any]], replies: dict[str, Any]
) -> dict[str, Any]:
    module_id = build.module_containing(*_MARKERS)
    if module_id is None:
        return {
            "status": "unavailable",
            "reason": "The installed frontend rates no config entry health "
            "(the integration health dialog arrives with Home Assistant 2026.12).",
        }
    name = _export_with(build, module_id, "issue_domain")
    shared = _fetched(build, replies)
    return {
        "status": "available",
        "entries": [
            {
                "entry_id": entry["entry"]["entry_id"],
                "domain": entry["entry"]["domain"],
                "title": entry["entry"]["title"],
                "health": build.run_export(
                    module_id,
                    name,
                    entry["entry"],
                    entry["entities"],
                    entry["states"],
                    shared["issues"],
                    shared["log"],
                    shared["flows"],
                    shared["setups"],
                    entry["loggers"],
                ),
            }
            for entry in entries
        ],
    }


async def _entry_inputs(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """What the dialog reads for ``entry``, besides the shared Core answers."""
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    try:
        loggers = (await async_get_integration(hass, entry.domain)).loggers or []
    except IntegrationNotFound:
        loggers = []
    return {
        "entry": json.loads(json_bytes(entry.as_json_fragment)),
        "entities": [json.loads(row.partial_json_repr or b"{}") for row in rows],
        "states": {
            row.entity_id: json.loads(state.as_dict_json)
            for row in rows
            if (state := hass.states.get(row.entity_id)) is not None
        },
        "loggers": list(loggers),
    }


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers."""

    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        if entry_id := msg.get("entry_id"):
            entry = hass.config_entries.async_get_entry(entry_id)
            if entry is None:
                raise HomeAssistantError(f"Config entry not found: {entry_id}")
            entries = [entry]
        else:
            entries = hass.config_entries.async_entries()
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_get_definitions(hass, timeout=15)
            if build is None:
                raise HomeAssistantError(
                    "The installed frontend's code could not be loaded"
                )
            inputs = [await _entry_inputs(hass, entry) for entry in entries]
            replies = {key: msg[key] for key in _FETCHED}
            result: dict[str, Any] = await hass.async_add_executor_job(
                _rate, build, inputs, replies
            )
        return {"result": result}

    def do_config_entry_health(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {
                vol.Required("type"): WS_CONFIG_ENTRY_HEALTH,
                vol.Optional("entry_id"): str,
                vol.Required("issues"): dict,
                vol.Required("log"): list,
                vol.Required("flows"): list,
                vol.Required("setups"): list,
            },
            do_config_entry_health,
            prep,
        )
    ]
