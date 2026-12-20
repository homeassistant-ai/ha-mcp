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
"""

from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

from homeassistant.core import split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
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
_FIND_MARKERS = ("hidden_platform", "hidden_domains")
_FIND_RE = re.compile(r"Object\.keys\([\w$]+\.states\)")
NOT_FOUND = "The installed frontend's entity rules were not found"


def _one(names: list[str]) -> str:
    if len(names) != 1:
        # The frontend changed its layout; a component update reads it.
        raise HomeAssistantError(NOT_FOUND)
    return names[0]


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
    defs = {
        m: build.export_definitions(m) for m in (can_toggle, sensors, summaries, find)
    }
    return {
        "can_toggle": (
            can_toggle,
            _one(
                [
                    n
                    for n, d in defs[can_toggle].items()
                    if _CAN_TOGGLE_MARKER in d and " in " in d
                ]
            ),
        ),
        "sensors": (
            sensors,
            _one(
                [
                    n
                    for n, d in defs[sensors].items()
                    if d.startswith("[") and _SENSOR_ENTITIES_MARKER in d
                ]
            ),
        ),
        "summaries": (
            summaries,
            _one([n for n, d in defs[summaries].items() if 'domain:"person"' in d]),
        ),
        "find": (find, _one([n for n, d in defs[find].items() if _FIND_RE.search(d)])),
    }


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
        # A summary without filters (alerts, energy) is computed from other
        # data than the entities, so it is not one of these.
        "home_summaries": {
            summary: build.run_export(
                *located["find"], data["sources"], summary_filters
            )
            for summary, summary_filters in filters.items()
            if summary_filters
        },
    }


def _entity(entry: er.RegistryEntry) -> dict[str, Any]:
    """The fields of ``hass.entities`` the frontend's entity filter reads."""
    entity = {
        "entity_id": entry.entity_id,
        "device_id": entry.device_id,
        "area_id": entry.area_id,
        "labels": sorted(entry.labels),
        "hidden": entry.hidden_by is not None,
        "entity_category": entry.entity_category,
        "platform": entry.platform,
    }
    return {key: value for key, value in entity.items() if value is not None}


def _inputs(hass: HomeAssistant) -> dict[str, Any]:
    """What the frontend hands its rules, read from Core."""
    states = {
        state.entity_id: json_loads(state.as_dict_json)
        for state in hass.states.async_all()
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
            },
            "devices": devices,
            "areas": {
                area.id: {"area_id": area.id, "floor_id": area.floor_id}
                for area in ar.async_get(hass).async_list_areas()
            },
            "floors": {
                floor.floor_id: {"floor_id": floor.floor_id}
                for floor in fr.async_get(hass).async_list_floors()
            },
        },
    }


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers."""

    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_get_definitions(hass, timeout=15)
            if build is None:
                raise HomeAssistantError(
                    "The installed frontend's code could not be loaded"
                )
            result: dict[str, Any] = await hass.async_add_executor_job(
                _insights, build, _inputs(hass)
            )
        return {"result": result}

    def do_overview_insights(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {vol.Required("type"): WS_OVERVIEW_INSIGHTS},
            do_overview_insights,
            prep,
        )
    ]
