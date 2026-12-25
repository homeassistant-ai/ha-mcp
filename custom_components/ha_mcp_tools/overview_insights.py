"""What the frontend makes of the entities, for ``ha_mcp_tools/overview_insights``.

The overview's ``ai_insights`` and ``home_summaries`` are the frontend's own
rules, the installed build's exports called on Core's data on a page host
(``page_host``):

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
import logging
import time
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
from .page_host import HostedPage, kept_page
from .websocket_api.registries import _area_row
from .websocket_api.registry import _resolve_registries
from .websocket_api.search import _search_hidden, _visibility_param_schema

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

# Each rule's source file in the frontend.
SOURCES = {
    "can_toggle": "src/common/entity/can_toggle_domain.ts",
    "sensors": "src/common/const.ts",
    "summaries": "src/panels/lovelace/strategies/home/helpers/home-summaries.ts",
    "find": "src/common/entity/entity_filter.ts",
    "ungrouped": "src/data/group.ts",
}
# What tells each rule from its file's other exports is what it answers.
_INSIGHTS_JS = r"""
var __rules = {};
function __loadInsights(modules) {
  __rules.canToggle = __export(modules.can_toggle, function (can) {
    return can({ light: { turn_on: {}, turn_off: {} } }, 'light') === true && can({}, 'light') === false;
  });
  __rules.sensors = __export(modules.sensors, function (domains) {
    return Array.isArray(domains) && domains.indexOf('sensor') >= 0 && domains.indexOf('binary_sensor') >= 0;
  });
  __rules.summaries = __export(modules.summaries, function (filters) {
    return Array.isArray(filters.alerts) && Array.isArray(filters.light);
  });
  var states = { 'light.group': { entity_id: 'light.group', state: 'on', attributes: { entity_id: ['light.lamp'] } },
    'light.lamp': { entity_id: 'light.lamp', state: 'on', attributes: {} },
    'switch.plug': { entity_id: 'switch.plug', state: 'on', attributes: {} } };
  __rules.find = __export(modules.find, function (find) {
    var sources = { states: states, entities: {}, devices: {}, areas: {}, floors: {} };
    return String(find(sources, [{ domain: 'switch' }])) === 'switch.plug';
  });
  __rules.ungrouped = __export(modules.ungrouped, function (ungroup) {
    return String(ungroup(['light.group', 'light.lamp'], states)) === 'light.lamp';
  });
}
function __insights(data) {
  var filters = __rules.summaries, summaries = {};
  // Alerts counts the card's configured alert entities and energy reads the
  // energy collection; neither has entity filters.
  Object.keys(filters).forEach(function (summary) {
    if (filters[summary] && filters[summary].length)
      summaries[summary] = __rules.find(data.sources, filters[summary]);
  });
  if ('light' in summaries) summaries.light = __rules.ungrouped(summaries.light, data.states);
  return {
    controllable: data.domains.filter(function (domain) { return __rules.canToggle(data.services, domain); }),
    sensors: data.domains.filter(function (domain) { return __rules.sensors.indexOf(domain) >= 0; }),
    summaries: summaries,
  };
}
"""
NOT_FOUND = (
    "The installed frontend's entity rules were not found, so ai_insights "
    "and home_summaries are left out"
)


class InsightRules(HostedPage):
    """The frontend's rules for the overview."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, *SOURCES.values())
        try:
            self.load(_INSIGHTS_JS)
            self.call(
                "__loadInsights",
                {rule: self.module(source) for rule, source in SOURCES.items()},
            )
        except BaseException:
            self.close()
            raise


def _insights(build: FrontendBuild, data: dict[str, Any]) -> dict[str, Any]:
    data["domains"] = sorted(
        {split_entity_id(entity_id)[0] for entity_id in data["states"]}
    )
    try:
        found = kept_page(build, InsightRules).use(
            time.monotonic() + cd.CARD_WORK_SECONDS,
            lambda page: page.call("__insights", data),
        )
    except ValueError as err:
        # A layout the reader does not know, or a rule that failed on this data.
        _LOGGER.warning("The frontend's entity rules were not found", exc_info=True)
        return {"status": "unavailable", "reason": NOT_FOUND, "error": str(err)}
    return {
        "status": "available",
        "ai_insights": {
            "controllable_devices": found["controllable"],
            "monitoring_sensors": found["sensors"],
        },
        "home_summaries": found["summaries"],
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
