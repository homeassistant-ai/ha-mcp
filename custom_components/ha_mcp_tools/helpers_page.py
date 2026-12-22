"""The helpers Settings > Helpers lists, by the installed frontend's own code.

The page decides which entities are helpers, and which it can edit, in its
element's methods rather than in an export. Their expressions are read from the
page module's source by the names its methods keep in every build, and run on
the data Core sends the page, as ``energy_suggestions`` runs the energy
panel's filter.
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources
from homeassistant.loader import async_get_integrations
from homeassistant.setup import async_get_loaded_integrations
from homeassistant.util.json import json_loads

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import _balanced_end

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_MARKERS = ("_helperEntityIds", "_fetchEntitySources", "attributes.restored")
_NOT_FOUND = "The installed frontend's Helpers page was not found"

# _fetchEntitySources keeps the helper manifests and the entity sources of
# their domains; the translation load that follows needs the browser.
_SOURCES_RE = re.compile(
    r"async _fetchEntitySources\(\)\{const\[([\w$]+),([\w$]+)\]=await "
    r"Promise\.all\(\["
)
_SOURCES_END_RE = re.compile(r"[\w$]+\.size&&this\.hass\.loadBackendTranslation")
_SOURCE_VAR_RE = re.compile(r"this\._entitySource=([\w$]+)")
_IDS_RE = re.compile(r"_helperEntityIds=\(0,[\w$]+\.[\w$]+\)\(")
_SET_VAR_RE = re.compile(r"const ([\w$]+)=this\._helperEntityIds\(")
_FILTER_RE = re.compile(r"Object\.values\(this\.hass\.states\)\.filter\(")
_ITEMS_RE = re.compile(r"_getItems=\(0,[\w$]+\.[\w$]+\)\(")
_ROW_RE = re.compile(r"\.map\(([\w$]+)=>\{const ([\w$]+)=(.+?);return \2&&delete ")
_GETTER_ARGS_RE = re.compile(r"\(0,[\w$]+\.[\w$]+\)\(([\w$]+)\),([\w$]+),")
_EDITABLE_RE = re.compile(r",editable:(.+?),type:(.+?),configEntry:")


def _expression(build: FrontendBuild) -> tuple[str, str]:
    """The page module and one expression that runs its rule on Core's data:
    ``(sources, manifests, registry, entries, states)`` to the page's helper
    rows, each ``[entity_id, has_config_entry, editable, type]``."""
    module_id = build.module_containing(*_MARKERS)
    if module_id is None:
        raise HomeAssistantError(_NOT_FOUND)
    body = build.module_body(module_id)
    sources = _SOURCES_RE.search(body)
    if sources is None:
        raise HomeAssistantError(_NOT_FOUND)
    start = _balanced_end(body, sources.end() - 1) + 1  # past "]),"
    end = _SOURCES_END_RE.search(body, start)
    source_var = _SOURCE_VAR_RE.search(body, start)
    ids = _IDS_RE.search(body)
    set_var = _SET_VAR_RE.search(body)
    keep = _FILTER_RE.search(body)
    items = _ITEMS_RE.search(body)
    if None in (end, source_var, ids, set_var, keep, items):
        raise HomeAssistantError(_NOT_FOUND)
    assert end and source_var and ids and set_var and keep and items
    row = _ROW_RE.search(body, items.end())
    shown = _EDITABLE_RE.search(body, items.end())
    getter_args = _GETTER_ARGS_RE.search(row.group(3)) if row else None
    if row is None or shown is None or getter_args is None:
        raise HomeAssistantError(_NOT_FOUND)
    prepare = (
        body[start : end.start()]
        .lstrip(",")
        .replace("this._helperManifests=", "__manifests=")
    )
    ids_arrow = body[ids.end() : _balanced_end(body, ids.end() - 1) - 1]
    keep_arrow = body[keep.end() : _balanced_end(body, keep.end() - 1) - 1]
    state, entry, getter = row.group(1), row.group(2), row.group(3)
    registry, entries = getter_args.group(1), getter_args.group(2)
    editable = shown.group(1)
    kind = shown.group(2).replace("this._entitySource", "__src")
    # Each piece runs in its own scope under the build's own local names.
    sources_fn = (
        f"({sources.group(1)},{sources.group(2)})=>{{let __manifests;let {prepare};"
        f"return [__manifests,{source_var.group(1)}]}}"
    )
    rows_fn = (
        f"({registry},{entries})=>{{"
        f"const {set_var.group(1)}=({ids_arrow})({registry},__src,__manifests);"
        f"return Object.values(__states).filter({keep_arrow}).map({state}=>{{"
        f"const {entry}={getter};"
        f"return [{state}.entity_id,{entry}!==void 0,!!({editable}),{kind}]}})}}"
    )
    expr = (
        "(__sources,__all_manifests,__registry,__entries,__states)=>{"
        f"const [__manifests,__src]=({sources_fn})(__sources,__all_manifests);"
        f"return ({rows_fn})(__registry,__entries)}}"
    )
    return module_id, expr


def _rows(build: FrontendBuild, data: dict[str, Any]) -> list[dict[str, Any]]:
    module_id, expr = _expression(build)
    rows = build.run_expression(
        module_id,
        expr,
        data["sources"],
        data["manifests"],
        data["registry"],
        data["entries"],
        data["states"],
    )
    states = data["states"]
    return [
        {
            "entity_id": e,
            "name": (states.get(e) or {}).get("attributes", {}).get("friendly_name"),
            "config_entry": c,
            "editable": d,
            "type": t,
        }
        for e, c, d, t in rows
    ]


async def _inputs(hass: HomeAssistant) -> dict[str, Any]:
    """What Core sends the Helpers page: entity sources, the loaded
    integrations' manifests (``manifest/list``), the entity registry, the
    config entries and the states."""
    loaded = await async_get_integrations(hass, async_get_loaded_integrations(hass))
    registry = er.async_get(hass)
    return {
        "sources": {
            entity_id: {"domain": info["domain"]}
            for entity_id, info in entity_sources(hass).items()
        },
        "manifests": [
            integration.manifest
            for integration in loaded.values()
            if not isinstance(integration, Exception)
        ],
        "registry": [
            json_loads(entry.partial_json_repr)
            for entry in registry.entities.values()
            if entry.partial_json_repr is not None
        ],
        "entries": {
            entry.entry_id: {"entry_id": entry.entry_id, "domain": entry.domain}
            for entry in hass.config_entries.async_entries()
        },
        "states": {
            state.entity_id: json_loads(state.as_dict_json)
            for state in hass.states.async_all()
        },
    }


async def _helper_page_rows(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_get_definitions(hass, timeout=15)
        if build is None:
            raise HomeAssistantError(
                "The installed frontend's code could not be loaded"
            )
        data = await _inputs(hass)
        rows = await hass.async_add_executor_job(_rows, build, data)
    return {"rows": rows}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="helper_page_rows",
        schema={},
        handler=_helper_page_rows,
        capability="helper_page_rows",
    ),
)
