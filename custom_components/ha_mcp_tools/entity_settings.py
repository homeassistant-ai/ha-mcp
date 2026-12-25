"""An entity's settings in Core, read, checked and written in process.

``ha_mcp_tools/exposure_settings`` returns Core's assistants with their
"expose new entities" flag and Core's exposure settings of single entities:
``homeassistant/expose_entity/list`` leaves out what is stored as not exposed,
and no Core command lists the assistants. ``ha_mcp_tools/sensor_options`` has
Core's own ``config__update_entity_settings`` tool check and write a sensor's options:
``config/entity_registry/update`` stores any option unchecked.
``ha_mcp_tools/ui_option_check`` checks those of the other domains, which that
tool does not take: it opens the installed frontend's entity settings editor on a
page, and the editor's selects say what the UI offers.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from . import card_definitions as cd
from . import page_scripts
from .card_page import PAGE_MEMORY, FrontendPage
from .component_command import ComponentCommand
from .core_tool import _raised, call_core_tool
from .error_wording import unknown_entity

if TYPE_CHECKING:
    from collections.abc import Callable

    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

_EDITOR = "src/panels/config/entities/entity-registry-settings-editor.ts"
_EDITOR_JS = r"""
var __editor = null, __saved = null, __selects = [], __failed = null;
function __openEditor(p) {
  var key = function (k) { return k; };
  var hass = { states: p.states, devices: p.devices, areas: p.areas, entities: {}, floors: {}, labels: {},
    config: { components: [] }, language: 'en', locale: { language: 'en', number_format: 'language' },
    localize: key, formatEntityName: key,
    loadBackendTranslation: function () { return Promise.resolve(key); },
    callWS: function (message) {
      if (message.type === 'config/entity_registry/update') {
        __saved = message;  // kept here, never sent
        return new Promise(function () {});
      }
      var answer = JSON.parse(__core(JSON.stringify(message)));
      return answer ? Promise.resolve(answer) : Promise.reject(new Error(message.type));
    } };
  var app = document.createElement('home-assistant');
  document.body.appendChild(app);
  __editor = document.createElement('entity-registry-settings-editor');
  __editor.hass = hass;
  // From frontend 20261223 the editor asks for its inputs instead: groups named
  // hass..., each some of hass's fields, or one field by its name.
  __editor.addEventListener('context-request', function (event) {
    var name = String(event.context);
    if (name in hass) event.callback(hass[name], function () {});
    else if (name.indexOf('hass') === 0) event.callback(hass, function () {});
  });
  __editor.entry = p.entry;
  app.attachShadow({ mode: 'open' }).appendChild(__editor);
}
// The template's elements with what it binds to them.
function __bound(result, out) {
  if (Array.isArray(result)) { result.forEach(function (r) { __bound(r, out); }); return out; }
  if (!result || !result.strings || !result.values) return out;
  var element = {};
  result.strings.forEach(function (text, i) {
    if (/<[a-z]/.test(text)) { element = {}; out.push(element); }
    if (i >= result.values.length) return;
    var name = text.match(/([.@?]?[A-Za-z-]+)=["']?$/);
    if (name) element[name[1]] = result.values[i];
    else __bound(result.values[i], out);
  });
  return out;
}
// Each select is set to a mark; the save message says which option holds it.
function __save() {
  __selects = __bound(__editor.render(), []).filter(function (e) {
    return Array.isArray(e['.options']) && typeof e['@selected'] === 'function'; });
  __selects.forEach(function (s, i) {
    s['@selected'].call(__editor, { detail: { value: 'ha-mcp-' + i } }); });
  __editor.updateEntry().catch(function (e) { __failed = String(e); });
}
function __offered() {
  if (!__saved) throw new Error(__failed || 'the editor saved nothing');
  var offered = {}, options = __saved.options || {};
  Object.keys(options).forEach(function (key) {
    __selects.forEach(function (s, i) {
      if (options[key] === 'ha-mcp-' + i) offered[key] = s['.options'].map(function (o) {
        return o && typeof o === 'object' ? o.value : o; }); }); });
  return { domain: __saved.options_domain || null, offered: offered };
}
"""


def _do_exposure_settings(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{assistants: {id: {expose_new_entities}}, entities: {id: {entity_id,
    settings}}}``.

    Core keeps the settings of an entity without a registry entry under the id
    they were written with, the state's id when there is a state. ``settings``
    is ``None`` for an entity with a state Core stores nothing for; an id with
    neither is left out.
    """
    from homeassistant.components.homeassistant.exposed_entities import (
        DATA_EXPOSED_ENTITIES,
        KNOWN_ASSISTANTS,
        async_get_entity_settings,
    )
    from homeassistant.exceptions import HomeAssistantError

    exposed = hass.data[DATA_EXPOSED_ENTITIES]
    entities: dict[str, Any] = {}
    for sent in msg["entity_ids"]:
        state = hass.states.get(sent)
        entity_id = state.entity_id if state else sent
        try:
            settings = async_get_entity_settings(hass, entity_id)
        except HomeAssistantError as exc:
            if not unknown_entity(exc):
                raise
            if state is None:
                continue
            settings = None
        entities[sent] = {"entity_id": entity_id, "settings": settings}
    return {
        "assistants": {
            assistant: {
                "expose_new_entities": exposed.async_get_expose_new_entities(assistant)
            }
            for assistant in KNOWN_ASSISTANTS
        },
        "entities": entities,
    }


async def _sensor_options(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The answer of Core's tool to ``options`` for a sensor: it refuses one it
    does not take, or writes them all beside those stored; ``entity_entry`` is
    the entry then. ``registered`` is false for an entity without a registry
    entry, which it refuses too.

    The tool also takes the entry's other settings, so the options are first
    held to the part of its own schema for a sensor's. Of those it does not
    take, one the entry stores already, like the precision Core suggests, may be
    sent back unchanged, and null drops it."""
    import probatio
    from homeassistant.components.config.llm import (
        _SENSOR_OPTIONS,
        UpdateEntitySettingsTool,
    )
    from homeassistant.helpers import entity_registry as er

    # Core's update command lowercases the id it is sent; its tool does not.
    entity_id = msg["entity_id"].lower()
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    stored: dict[str, Any] = dict(entry.options.get("sensor", {})) if entry else {}
    options = {
        key: value
        for key, value in msg["options"].items()
        if key in _SENSOR_OPTIONS
        or key not in stored
        or value not in (None, stored[key])
    }
    dropped = [k for k in stored if k in msg["options"] and msg["options"][k] is None]
    schema = UpdateEntitySettingsTool.parameters.schema.items()
    try:
        probatio.Schema({k: v for k, v in schema if str(k) in _SENSOR_OPTIONS})(options)
    except probatio.Invalid as err:
        ok, answer = False, _raised(err)
    else:
        ok, answer = await call_core_tool(
            hass,
            msg["ha_mcp_context"],
            "config__update_entity_settings",
            {**options, "entity_id": entity_id},
        )
    reply = {"ok": ok, "answer" if ok else "error": answer, "registered": bool(entry)}
    if ok and (saved := registry.async_get(entity_id)):
        left = dict(saved.options.get("sensor", {}))
        if dropped and any(key in left for key in dropped):
            kept = {k: v for k, v in left.items() if k not in dropped}
            saved = registry.async_update_entity_options(
                entity_id, "sensor", kept or None
            )
        reply["entity_entry"] = saved.extended_dict
    return reply


class _Answer:
    """Stands for the connection a Core command answers on."""

    result: Any = None

    def send_result(self, _id: int, result: Any = None) -> None:
        self.result = result


def offered_by_ui(
    build: FrontendBuild, data: dict[str, Any], core: Callable[[str], str]
) -> dict[str, Any]:
    """``{domain, offered: {option: [values]}}``: the selects the entity settings
    editor of ``build`` shows for ``data`` (``entry`` and, of what the browser
    holds, its state, device and area); ``core`` answers what it asks Core."""
    page = FrontendPage(build)
    try:
        modules = page._start(
            page_scripts.read_bundled(), {"editor": _EDITOR}, PAGE_MEMORY
        )
        page._context_call("add_callable", "__core", core)
        page._run("eval", _EDITOR_JS)
        page._run("require", modules["editor"])
        page._settle_page()
        for step, argument in (("__openEditor", data), ("__save", None)):
            page._run("call", {"name": step, "argument": argument})
            page._settle_page()
        offered: dict[str, Any] = page._run(
            "call", {"name": "__offered", "argument": None}
        )
        return offered
    finally:
        page.close()


def _lock_says(
    hass: HomeAssistant, msg: dict[str, Any]
) -> tuple[list[str], str | None]:
    """The options a lock's own check of a call's code read, and what it says
    against them. A lock that is not loaded or takes no code reads none, and an
    empty code is none to check: the lock would judge its stored one instead."""
    from homeassistant.components.lock.const import DATA_COMPONENT
    from homeassistant.exceptions import ServiceValidationError

    code = msg["options"].get("default_code")
    component = hass.data.get(DATA_COMPONENT)
    lock = component and component.get_entity(msg["entity_id"].lower())
    if msg["domain"] != "lock" or not code or not lock or not lock.code_format:
        return [], None
    try:
        lock.add_default_code({"code": code})
    except ServiceValidationError as err:
        return ["default_code"], str(err)
    return ["default_code"], None


async def _ui_option_check(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{refusal, checked: [keys], save, warning}`` for the options of ``domain``. Where
    the editor has selects for them, a value it does not offer is refused, and an
    option it lacks, unless the entry already stores one by that name. It has no
    opinion on a domain it shows none for, nor on an entity without a state or a
    registry entry. ``save`` is what to store: Core's update replaces the options of a
    domain, so it holds the stored ones too, as the UI sends them back; null
    drops one and no options at all clear them. ``warning`` is what a lock says
    against a default code, which the UI flags beside the field but still stores."""
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import area_registry as ar
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er
    from homeassistant.helpers.json import json_bytes

    domain = msg["domain"]
    given = {key: value for key, value in msg["options"].items() if value is not None}
    entry = er.async_get(hass).async_get(msg["entity_id"].lower())
    stored: dict[str, Any] = dict(entry.options.get(domain, {})) if entry else {}
    kept = {k: v for k, v in stored.items() if k not in msg["options"]}
    save = {**kept, **given} if msg["options"] else {}
    state = hass.states.get(msg["entity_id"])
    if not given or entry is None or state is None or entry.domain != domain:
        return {"refusal": None, "checked": [], "save": save, "warning": None}

    unread: list[Exception] = []

    async def ask(message: dict[str, Any]) -> Any:
        handler, _ = hass.data["websocket_api"][message["type"]]
        answer = _Answer()
        handler(hass, answer, {"id": 1, **message})
        return answer.result

    def core(sent: str) -> str:
        message = json.loads(sent)
        # The editor's own lists; it may read nothing else through this.
        if not message["type"].endswith("convertible_units"):
            return "null"
        asked = asyncio.run_coroutine_threadsafe(ask(message), hass.loop)
        try:
            return json.dumps(asked.result(cd.CARD_WORK_SECONDS))
        except Exception as err:
            # QuickJS cannot carry it: the page gets no answer, the caller the error.
            _LOGGER.warning("Core did not answer %s", sent, exc_info=True)
            unread.append(err)
            return "null"

    device = dr.async_get(hass).async_get(entry.device_id) if entry.device_id else None
    areas = {
        area.id: {"area_id": area.id, "name": area.name}
        for area_id in (entry.area_id, device and device.area_id)
        if area_id and (area := ar.async_get(hass).async_get_area(area_id))
    }
    data = {
        "entry": json.loads(json_bytes(entry.extended_dict)),
        "states": {entry.entity_id: json.loads(state.as_dict_json)},
        "devices": {device.id: json.loads(json_bytes(device.dict_repr))}
        if device
        else {},
        "areas": areas,
    }
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            ui = await hass.async_add_executor_job(offered_by_ui, build, data, core)
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    if unread:
        raise HomeAssistantError(str(unread[0])) from unread[0]
    offered = ui["offered"] if ui["domain"] == domain else {}
    checked = [key for key in given if key in offered]
    read, warning = _lock_says(hass, msg)
    refused = [
        f"'{key}' cannot be '{given[key]}'. The entity settings offer: "
        + ", ".join(map(str, offered[key]))
        for key in checked
        if given[key] not in offered[key]
    ] + [
        f"The entity settings have no '{key}'. They offer: {', '.join(offered)}"
        for key in given
        if offered and key not in offered and key not in stored
    ]
    return {
        "refusal": "; ".join(refused) or None,
        "checked": checked + read,
        "save": save,
        "warning": warning,
    }


async def _exposure_settings(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    return _do_exposure_settings(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="exposure_settings",
        schema={
            vol.Optional("entity_ids", default=list): [str],
        },
        handler=_exposure_settings,
    ),
    ComponentCommand(
        name="sensor_options",
        schema={
            vol.Required("entity_id"): str,
            vol.Required("options"): dict,
        },
        handler=_sensor_options,
    ),
    ComponentCommand(
        name="ui_option_check",
        schema={
            vol.Required("entity_id"): str,
            vol.Required("domain"): str,
            vol.Required("options"): dict,
        },
        handler=_ui_option_check,
    ),
)
