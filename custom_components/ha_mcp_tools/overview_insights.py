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
  ``findFilteredEntities`` selects with them.

With the server's ``visibility`` wire, the entities it hides are left out of
Core's data before the rules run, as ``search`` leaves them out.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import split_entity_id
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers.json import json_bytes
from homeassistant.util.json import json_loads

from . import card_definitions as cd

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

WS_OVERVIEW_INSIGHTS = "ha_mcp_tools/overview_insights"
CAPABILITY = "overview_insights"
# The module of SPECIAL_TOGGLE_ACTIONS and getToggleAction; canToggleDomain
# imports it and returns whether both actions are among the domain's services.
_TOGGLE_ACTION_MARKERS = ("close_valve", "open_cover", "unlock")
_CAN_TOGGLE_MARKER = ",!1);return"
_SENSOR_ENTITIES_MARKER = '"calendar","camera"'
_SUMMARY_FILTER_MARKERS = ('domain:"person"', 'media_player",entity_category:"none"')
_FIND_MARKERS = ("hidden_platform", "hidden_domains", "Object.keys(")
_FIND_RE = re.compile(r"Object\.keys\([\w$]+\.states\)")
NOT_FOUND = (
    "The installed frontend's entity rules were not found, so ai_insights "
    "and home_summaries are left out"
)


def _export(
    build: FrontendBuild, module_id: str, test: Callable[[str], bool]
) -> tuple[str, str] | None:
    """``module_id`` and the name of its one export whose code passes ``test``;
    None when the frontend's layout has changed."""
    names = [n for n, d in build.export_definitions(module_id).items() if test(d)]
    return (module_id, names[0]) if len(names) == 1 else None


def _exports(build: FrontendBuild) -> dict[str, tuple[str, str]] | None:
    """Each rule's module and export name."""
    toggle_actions = build.module_containing(*_TOGGLE_ACTION_MARKERS)
    can_toggle = toggle_actions and build.module_containing(
        f"({toggle_actions})", _CAN_TOGGLE_MARKER
    )
    sensors = build.module_containing(_SENSOR_ENTITIES_MARKER)
    summaries = build.module_containing(*_SUMMARY_FILTER_MARKERS)
    find = build.module_containing(*_FIND_MARKERS)
    if not (can_toggle and sensors and summaries and find):
        return None
    located = {
        "can_toggle": _export(
            build, can_toggle, lambda d: _CAN_TOGGLE_MARKER in d and " in " in d
        ),
        "sensors": _export(
            build, sensors, lambda d: d.startswith("[") and _SENSOR_ENTITIES_MARKER in d
        ),
        "summaries": _export(
            build, summaries, lambda d: _SUMMARY_FILTER_MARKERS[0] in d
        ),
        "find": _export(build, find, lambda d: _FIND_RE.search(d) is not None),
    }
    if None in located.values():
        return None
    return {rule: found for rule, found in located.items() if found}


def _insights(build: FrontendBuild, data: dict[str, Any]) -> dict[str, Any]:
    located = _exports(build)
    if located is None:
        return {"status": "unavailable", "reason": NOT_FOUND}
    domains = sorted({split_entity_id(entity_id)[0] for entity_id in data["states"]})
    sensor_domains = build.run_export(*located["sensors"])
    filters = build.run_export(*located["summaries"])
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
        # Alerts counts the card's configured alert entities and energy reads
        # the energy collection; neither has entity filters.
        "home_summaries": {
            summary: build.run_export(
                *located["find"], data["sources"], summary_filters
            )
            for summary, summary_filters in filters.items()
            if summary_filters
        },
    }


def _entity(entry: er.RegistryEntry) -> dict[str, Any]:
    """The fields of ``hass.entities`` the frontend's entity filter reads. The
    frontend maps Core's display rows to ``hass.entities`` inline in its app
    entry, with no export to run, so this names the fields it reads."""
    entity = {
        "entity_id": entry.entity_id,
        "device_id": entry.device_id,
        "area_id": entry.area_id,
        "labels": sorted(entry.labels),
        "hidden": entry.hidden,
        "entity_category": entry.entity_category,
        "platform": entry.platform,
    }
    return {key: value for key, value in entity.items() if value is not None}


def _inputs(hass: HomeAssistant, hidden: set[str]) -> dict[str, Any]:
    """What the frontend hands its rules, read from Core, without the
    ``hidden`` entities."""
    from homeassistant.components.config.floor_registry import (
        _entry_dict as floor_row,
    )

    states = {
        state.entity_id: json_loads(state.as_dict_json)
        for state in hass.states.async_all()
        if state.entity_id not in hidden
    }
    registry = dr.async_get(hass)
    devices = {
        device.id: json_loads(device.json_repr)
        for device in [*registry.devices, *registry.child_devices]
        if device.json_repr is not None
    }
    return {
        "states": states,
        "services": {
            domain: {service: {} for service in services}
            for domain, services in hass.services.async_services().items()
        },
        "sources": {
            "states": states,
            "entities": {
                entry.entity_id: _entity(entry)
                for entry in er.async_get(hass).entities.values()
                if entry.entity_id not in hidden
            },
            "devices": devices,
            # The rows Core's area and floor list commands send the frontend.
            "areas": {
                area.id: json_loads(json_bytes(area.json_fragment))
                for area in ar.async_get(hass).async_list_areas()
            },
            "floors": {
                floor.floor_id: floor_row(floor)
                for floor in fr.async_get(hass).async_list_floors()
            },
        },
    }


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers."""

    from .websocket_api.schemas import _visibility_param_schema
    from .websocket_api.search import _resolve_registries, _search_hidden

    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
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
        return {"result": result}

    def do_overview_insights(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {
                vol.Required("type"): WS_OVERVIEW_INSIGHTS,
                vol.Optional("visibility"): _visibility_param_schema(),
            },
            do_overview_insights,
            prep,
        )
    ]
