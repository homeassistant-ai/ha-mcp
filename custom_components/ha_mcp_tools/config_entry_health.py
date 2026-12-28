"""Config entry health, for ``ha_mcp_tools/config_entry_health``.

From Home Assistant 2026.12 an integration entry's health dialog rates its
state, its enabled entities that are unavailable, its Repairs issues, its log
errors and warnings, the flows that need attention and its setup time. Only
the frontend computes that (``src/data/config_entry_health.ts``), so the
installed frontend's own function rates it here, on a page host (``page_host``).
The Repairs issues, system log, flows in progress and setup times arrive as
Core's WebSocket commands return them and go through the frontend's own fetch
helpers; the entry, its entity registry rows, their states and the
integration's loggers are read here, serialized as Core serializes them.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_bytes
from homeassistant.loader import IntegrationNotFound, async_get_integration

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import unreadable
from .page_host import HostedPage, kept_page

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/data/config_entry_health.ts"
# The dialog's inputs that Core's WebSocket API serves, each read through the
# frontend's own fetch helper for that command (it lowercases log levels, for
# one), as the dialog reads them: the helper's source file and its command.
_FETCHED = {
    "issues": ("src/data/repairs.ts", "repairs/list_issues"),
    "log": ("src/data/system_log.ts", "system_log/list"),
    "flows": ("src/data/config_flow.ts", "config_entries/flow/progress"),
    "setups": ("src/data/integration.ts", "integration/setup_info"),
}
_HEALTH_JS = r"""
var __rate = null, __fetchers = {}, __fetched = null;
// Stands for what a fetch helper is handed to ask Core with: the app's callWS,
// its connection or its hass, by frontend release.
function __asker(answer) {
  var ask = function (message) { return Promise.resolve(answer(message)); };
  ask.callWS = ask; ask.sendMessagePromise = ask; ask.connection = ask;
  return ask;
}
function __loadHealth(p) {
  // The health function rates a loaded entry with nothing against it as ok.
  __rate = __export(p.health, function (rate) {
    var rated = rate({ entry_id: 'e', domain: 'd', state: 'loaded', disabled_by: null },
      [], {}, [], [], [], [], []);
    return rated.status === 'ok' && rated.entities.total === 0;
  });
  // A fetch helper is the export that asks Core its command and nothing else.
  Object.keys(p.fetched).forEach(function (key) {
    __fetchers[key] = __export(p.fetched[key][0], function (fetch) {
      var asked = [];
      fetch(__asker(function (message) { asked.push(message.type); return []; }));
      return asked.length === 1 && asked[0] === p.fetched[key][1];
    });
  });
}
function __fetch(replies) {
  __fetched = {};
  Object.keys(__fetchers).forEach(function (key) {
    __fetchers[key](__asker(function () { return replies[key]; })).then(
      function (fetched) { __fetched[key] = fetched; },
      function (error) { __refused.push(key + ': ' + String(error && error.message || error)); });
  });
}
function __rated(entries) {
  var f = __fetched;
  return entries.map(function (e) {
    return __rate(e.entry, e.entities, e.states, f.issues.issues, f.log, f.flows, f.setups, e.loggers);
  });
}
"""


class _HealthRules(HostedPage):
    """The frontend's health function and the fetch helpers its dialog uses."""

    def __init__(self, build: FrontendBuild) -> None:
        sources = [source for source, _command in _FETCHED.values()]
        super().__init__(build, _SOURCE, *sources)
        try:
            self.load(_HEALTH_JS)
            fetched = {
                key: [self.module(source), command]
                for key, (source, command) in _FETCHED.items()
            }
            self.call(
                "__loadHealth", {"health": self.module(_SOURCE), "fetched": fetched}
            )
        except BaseException:
            self.close()
            raise

    def rate(
        self, entries: list[dict[str, Any]], replies: dict[str, Any]
    ) -> list[dict[str, Any]]:
        self.call("__fetch", replies)
        self.settle()
        if refused := self.call("__refusals"):
            raise ValueError("; ".join(refused))
        rated: list[dict[str, Any]] = self.call("__rated", entries)
        return rated


def _rate(
    build: FrontendBuild, entries: list[dict[str, Any]], replies: dict[str, Any]
) -> dict[str, Any]:
    if build.module_at(_SOURCE) is None:
        return {
            "status": "unavailable",
            "reason": str(unreadable(_SOURCE)),
        }
    rated = kept_page(build, _HealthRules).use(
        time.monotonic() + cd.CARD_WORK_SECONDS,
        lambda page: page.rate(entries, replies),
    )
    return {
        "status": "available",
        "entries": [
            {
                "entry_id": entry["entry"]["entry_id"],
                "domain": entry["entry"]["domain"],
                "title": entry["entry"]["title"],
                "health": health,
            }
            for entry, health in zip(entries, rated, strict=True)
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


async def _config_entry_health(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    if entry_id := msg.get("entry_id"):
        entries = [hass.config_entries.async_get_known_entry(entry_id)]
    else:
        entries = hass.config_entries.async_entries()
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            inputs = [await _entry_inputs(hass, entry) for entry in entries]
            replies = {key: msg[key] for key in _FETCHED}
            result: dict[str, Any] = await hass.async_add_executor_job(
                _rate, build, inputs, replies
            )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    return result


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="config_entry_health",
        schema={
            vol.Optional("entry_id"): str,
            vol.Required("issues"): dict,
            vol.Required("log"): list,
            vol.Required("flows"): list,
            vol.Required("setups"): list,
        },
        handler=_config_entry_health,
    ),
)
