"""What the frontend makes of the entities, for ``ha_mcp_tools/overview_insights``.

The overview's ``ai_insights`` and ``home_summaries`` are the frontend's own
rules, run from the installed build on Core's data:

* ``ai_insights.controllable_devices``: the state domains ``canToggleDomain``
  (``src/common/entity/can_toggle_domain.ts``) answers true for, given Core's
  services;
* ``ai_insights.monitoring_sensors``: the state domains in ``SENSOR_ENTITIES``
  (``src/common/const.ts``);
* ``home_summaries``: for each summary of the Home dashboard with entity
  filters (``HOME_SUMMARIES_FILTERS``), the entities the frontend's
  ``findFilteredEntities`` selects with them; for ``light``, without the light
  groups that have a listed member (``filterGroupsWithListedMembers``), as the
  dashboard's Lights card leaves them out.

With the server's ``visibility`` wire, the entities it hides are left out of
Core's data before the rules run, as ``search`` leaves them out.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.core import split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.util.json import json_loads

from . import card_definitions as cd
from .component_command import ComponentCommand
from .websocket_api.registries import _area_row
from .websocket_api.registry import _resolve_registries
from .websocket_api.search import _search_hidden, _visibility_param_schema

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_FIND_RE = re.compile(r"Object\.keys\([\w$]+\.states\)")
# Each rule's source file in the frontend, and what tells its export there from
# the file's others.
_RULES: dict[str, tuple[str, Callable[[str], bool]]] = {
    "can_toggle": ("src/common/entity/can_toggle_domain.ts", lambda d: True),
    "sensors": (
        "src/common/const.ts",
        lambda d: d.startswith("[") and '"calendar","camera"' in d,
    ),
    "summaries": (
        "src/panels/lovelace/strategies/home/helpers/home-summaries.ts",
        lambda d: 'domain:"person"' in d,
    ),
    "find": (
        "src/common/entity/entity_filter.ts",
        lambda d: _FIND_RE.search(d) is not None,
    ),
    "ungrouped": ("src/data/group.ts", lambda d: "=new Set(" in d),
}
NOT_FOUND = (
    "The installed frontend's entity rules were not found, so ai_insights "
    "and home_summaries are left out"
)


def _exports(build: FrontendBuild) -> dict[str, tuple[str, str]] | None:
    """Each rule's module and export name; None when the frontend's layout has
    changed."""
    located = {}
    for rule, (source, test) in _RULES.items():
        module_id = build.module_at(source)
        name = build.export_where(module_id, test) if module_id else None
        if module_id is None or name is None:
            return None
        located[rule] = (module_id, name)
    return located


def _insights(build: FrontendBuild, data: dict[str, Any]) -> dict[str, Any]:
    located = _exports(build)
    if located is None:
        return {"status": "unavailable", "reason": NOT_FOUND}
    domains = sorted({split_entity_id(entity_id)[0] for entity_id in data["states"]})
    sensor_domains = build.run_export(*located["sensors"])
    filters = build.run_export(*located["summaries"])
    # Alerts counts the card's configured alert entities and energy reads the
    # energy collection; neither has entity filters.
    summaries = {
        summary: build.run_export(*located["find"], data["sources"], summary_filters)
        for summary, summary_filters in filters.items()
        if summary_filters
    }
    if "light" in summaries:
        summaries["light"] = build.run_export(
            *located["ungrouped"], summaries["light"], data["states"]
        )
    return {
        "status": "available",
        "ai_insights": {
            "controllable_devices": [
                domain
                for domain in domains
                if build.run_export(*located["can_toggle"], data["services"], domain)
            ],
            "monitoring_sensors": [d for d in domains if d in sensor_domains],
        },
        "home_summaries": summaries,
    }


def _entity(entry: er.RegistryEntry) -> dict[str, Any]:
    """The fields of ``hass.entities`` the rules here and in
    ``statistics_issues`` read. The frontend maps Core's display rows to
    ``hass.entities`` inline in its app entry, with no export to run, so this
    names the fields it reads."""
    entity = {
        "entity_id": entry.entity_id,
        "name": entry.entity_name,
        "next_name_part": entry.next_name_part,
        "device_id": entry.device_id,
        "area_id": entry.area_id,
        "labels": sorted(entry.labels),
        "hidden": entry.hidden,
        "entity_category": entry.entity_category,
        "platform": entry.platform,
    }
    return {key: value for key, value in entity.items() if value is not None}


def frontend_sources(hass: HomeAssistant, entity_ids: set[str]) -> dict[str, Any]:
    """The states, entities, devices, areas and floors of the frontend's
    ``hass``, read from Core, with only the ``entity_ids`` of the first two."""
    from homeassistant.components.config.floor_registry import (
        _entry_dict as floor_row,
    )

    registry = dr.async_get(hass)
    return {
        "states": {
            state.entity_id: json_loads(state.as_dict_json)
            for state in hass.states.async_all()
            if state.entity_id in entity_ids
        },
        "entities": {
            entry.entity_id: _entity(entry)
            for entry in er.async_get(hass).entities.values()
            if entry.entity_id in entity_ids
        },
        "devices": {
            device.id: json_loads(device.json_repr)
            for device in [*registry.devices, *registry.child_devices]
            if device.json_repr is not None
        },
        # The rows Core's area and floor list commands send the frontend.
        "areas": {
            area.id: _area_row(area) for area in ar.async_get(hass).async_list_areas()
        },
        "floors": {
            floor.floor_id: floor_row(floor)
            for floor in fr.async_get(hass).async_list_floors()
        },
    }


def _inputs(hass: HomeAssistant, hidden: set[str]) -> dict[str, Any]:
    """What the frontend hands its rules, read from Core, without the
    ``hidden`` entities."""
    known = {*hass.states.async_entity_ids(), *er.async_get(hass).entities}
    sources = frontend_sources(hass, known - hidden)
    return {
        "states": sources["states"],
        "services": {
            domain: {service: {} for service in services}
            for domain, services in hass.services.async_services().items()
        },
        "sources": sources,
    }


async def _overview_insights(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    hidden: set[str] = set()
    warnings: list[str] = []
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        # No await between the hidden set and the states _inputs reads.
        if msg.get("visibility"):
            hidden, _known, warnings, _degraded = _search_hidden(
                hass, _resolve_registries(hass), msg["visibility"]
            )
        result: dict[str, Any] = await hass.async_add_executor_job(
            _insights, build, _inputs(hass, hidden)
        )
    if warnings:
        result["warnings"] = warnings
    return result


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="overview_insights",
        schema={vol.Optional("visibility"): _visibility_param_schema()},
        handler=_overview_insights,
    ),
)
