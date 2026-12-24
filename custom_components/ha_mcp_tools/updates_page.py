"""The Updates page and the update dialog, by the installed frontend's own code.

Which updates Settings > System > Updates lists, how it groups them, what a
group's button installs, how long "Check for updates" waits and what the
update dialog's install sends are decided in the frontend's elements, not in
an export. Their expressions are read from the built modules by the names
and literals those keep in a build and run on Core's data, as
``helpers_page`` runs the Helpers page's rule. A build whose code no longer
has them answers that the page or the dialog was not found.
"""

from __future__ import annotations

import asyncio
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.translation import async_get_translations
from homeassistant.util.json import json_loads

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import _balanced_end

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State

    from .frontend_build import FrontendBuild

# The frontend's source files the code is read from, by their source-map paths.
PAGE_SOURCE = "src/panels/config/core/ha-config-section-updates.ts"
DATA_SOURCE = "src/data/update.ts"
DIALOG_SOURCE = "src/dialogs/more-info/controls/more-info-update.ts"
TOGGLE_SOURCE = "src/dialogs/more-info/components/update/ha-more-info-update-backup.ts"
PAGE_NOT_FOUND = "The installed frontend's Updates page was not found"
DIALOG_NOT_FOUND = "The installed frontend's update dialog was not found"
# Where the frontend keeps the page's own texts (its group titles).
_PAGE_STRINGS = "ui.panel.config.updates."

# A build calls an imported function as ``(0,a.b)(...)`` or as ``a.b(...)``.
_IMPORTED = r"(?:\(0,[\w$]+\.[\w$]+\)|(?<![\w$.])[\w$]+\.[\w$]+)"
_SENT_RE = re.compile(r"([\w$]+)=\{entity_id:")
_SENT_END = "this._installError=void 0"
_SETTING_RE = re.compile(rf"await\s*{_IMPORTED}\(this\._api(?:\.callWS)?\)")
_TYPE_RE = re.compile(rf"({_IMPORTED})\(this\.stateObj,this\._entitySources\)")
_WAIT_RE = re.compile(r"setTimeout\([\w$]+,([\d.e]+)\)")
# The key of the alert the check shows in place of checking, picked by whether
# there are update entities at all.
_ALERT_RE = re.compile(r'const [\w$]+=(([\w$]+)\.length\?"\w+":"\w+")')


def _memoized(body: str, name: str) -> str | None:
    """The arrow an element keeps as ``this.<name>=memoize(<arrow>)``."""
    start = re.search(rf"this\.{name}={_IMPORTED}\(", body)
    end = _balanced_end(body, start.end() - 1) if start else -1
    return body[start.end() : end - 1] if start and end > 0 else None


def _method(body: str, head: str) -> tuple[str, str] | None:
    """What ``head`` captures (a method's parameter; "" without a group) and
    the code inside the bracket ``head`` ends at."""
    start = re.search(head, body)
    end = _balanced_end(body, start.end() - 1) if start else -1
    if start is None or end < 0:
        return None
    return (start.group(1) if start.groups() else ""), body[start.end() : end - 1]


def _page_expression(build: FrontendBuild) -> tuple[str, str]:
    """The page module and one expression that runs its lists and grouping on
    ``(states, sources, registry, strings, language)``."""
    module_id = build.module_at(PAGE_SOURCE)
    body = build.module_body(module_id) if module_id else ""
    installable, unavailable, skipped, group = (
        _memoized(body, name)
        for name in (
            "_filterInstallableUpdateEntities",
            "_filterNotInstallableUpdateEntities",
            "_filterSkippedUpdateEntities",
            "_groupUpdates",
        )
    )
    # What a group's button installs: _updateGroup's filter of its entities.
    pressed = _method(body, r"\.group\.entities\.filter\(")
    if module_id is None or None in (installable, unavailable, skipped, group, pressed):
        raise HomeAssistantError(PAGE_NOT_FOUND)
    assert pressed
    expr = (
        "(__states,__sources,__registry,__strings,__language)=>{"
        "const __name=s=>s.attributes.friendly_name||s.entity_id,"
        "__localize=k=>__strings[k],__ids=l=>l.map(e=>e.entity_id),"
        f"__not=({unavailable});"
        f"return{{groups:({group})(({installable})(__states,__name),__sources,"
        "__localize,__registry,__language).map(g=>({key:g.key,title:g.title,"
        "show_update_button:g.showUpdateButton,entity_ids:__ids(g.entities),"
        f"button_installs:__ids(g.entities.filter({pressed[1]}))}})),"
        "not_installable:__ids(__not(__states,__name,false)),"
        "not_installable_with_skipped:__ids(__not(__states,__name,true)),"
        f"skipped:__ids(({skipped})(__states,__name,true))}}}}"
    )
    return module_id, expr


def _check(
    build: FrontendBuild, states: list[Any], strings: dict[str, str]
) -> dict[str, Any]:
    """Which entities "Check for updates" asks to update, the seconds it waits
    afterwards, and the alert it shows when it asks none
    (``checkForEntityUpdates``)."""
    module_id = build.module_at(DATA_SOURCE)
    name = module_id and build.export_where(module_id, lambda d: '"update_entity"' in d)
    if not module_id or not name:
        raise HomeAssistantError(PAGE_NOT_FOUND)
    code = build.export_definitions(module_id)[name]
    wait = _WAIT_RE.search(code)
    alert = _ALERT_RE.search(code)
    # Every filter it applies before the call, run on the update states.
    filters = []
    for start in re.finditer(r"\.filter(\()", code[: code.index('"update_entity"')]):
        end = _balanced_end(code, start.end() - 1)
        if end < 0:
            raise HomeAssistantError(PAGE_NOT_FOUND)
        filters.append(code[start.end() : end - 1])
    if not wait or not filters or not alert:
        raise HomeAssistantError(PAGE_NOT_FOUND)
    asked = "".join(f".filter({arrow})" for arrow in filters)
    asks = build.run_expression(
        module_id, f"__states=>__states{asked}.map(e=>e.entity_id)", states
    )
    key = build.run_expression(module_id, f"{alert.group(2)}=>{alert.group(1)}", states)
    return {
        "check_asks": asks,
        "check_alert": None
        if asks
        else {
            "title": strings.get(f"{_PAGE_STRINGS}{key}.title"),
            "text": strings.get(f"{_PAGE_STRINGS}{key}.description"),
        },
        "check_wait": float(wait.group(1)) / 1000,
    }


def _toggle_expression(build: FrontendBuild) -> tuple[str, str]:
    """The backup toggle's module and an expression giving ``createBackup``
    for each state, with the toggle as it loads (choice ``null``) or switched
    on or off (choice ``true`` or ``false``)."""
    module_id = build.module_at(TOGGLE_SOURCE)
    body = build.module_body(module_id) if module_id else ""
    value = _method(body, r"get createBackup\(\)\{")
    load = _method(body, r"async _fetchUpdateBackupConfig\(([\w$]+)\)\{")
    kinds = _method(body, r"(?<!this\.)_isHaOrOsUpdate\(([\w$]+)\)\{")
    kind = _TYPE_RE.search(body)
    if module_id is None or None in (value, load, kinds, kind):
        raise HomeAssistantError(DIALOG_NOT_FOUND)
    assert value and load and kinds and kind
    # The element awaits Core's backup-before-update settings; here they are an
    # argument. Its own catch logs an error and loads "no backup": here that
    # error ends the read, so a load that failed is not read as a setting
    # that is off.
    loading, reads = _SETTING_RE.subn("__read()", load[1])
    if reads != 1 or "await" in loading:
        raise HomeAssistantError(DIALOG_NOT_FOUND)
    expr = (
        "(__states,__sources,__components,__settings,__choice)=>{"
        "const console={error(e){throw e}},__read=()=>__settings;"
        "return __states.map(__state=>{"
        "const __el={stateObj:__state,_entitySources:__sources,"
        "_config:{components:__components},_createBackup:false,"
        f"_isHaOrOsUpdate({kinds[0]}){{{kinds[1]}}}}};"
        f"if(__choice===null)(function({load[0]}){{{loading}}})"
        f".call(__el,{kind.group(1)}(__state,__sources));"
        "else __el._createBackup=__choice;"
        f"return(function(){{{value[1]}}}).call(__el)}})}}"
    )
    return module_id, expr


def _sent_expression(build: FrontendBuild) -> tuple[str, str]:
    """The dialog module and an expression giving what its install sends for
    each state, given the toggle's ``createBackup`` for it."""
    module_id = build.module_at(DIALOG_SOURCE)
    body = build.module_body(module_id) if module_id else ""
    install = _method(body, r"async _handleInstall\(\)\{")
    built, end, _ = install[1].partition(_SENT_END) if install else ("", "", "")
    data = _SENT_RE.search(built)
    if module_id is None or not end or data is None:
        raise HomeAssistantError(DIALOG_NOT_FOUND)
    expr = (
        "(__states,__toggles)=>__states.map((__state,__i)=>"
        f"(function(){{{built}0;return {data.group(1)}}})"
        ".call({stateObj:__state,_backupElement:{createBackup:__toggles[__i]}}))"
    )
    return module_id, expr


def _button_disabled(build: FrontendBuild, states: list[Any]) -> list[bool]:
    """``updateButtonIsDisabled`` for each state."""
    module_id = build.module_at(DATA_SOURCE)
    name = module_id and build.export_where(
        module_id, lambda d: '"off"===' in d and "{" not in d
    )
    if not name:
        raise HomeAssistantError(DIALOG_NOT_FOUND)
    return [bool(build.run_export(str(module_id), name, state)) for state in states]


@lru_cache(maxsize=4)
def _page_strings(static: Path, language: str) -> dict[str, str]:
    """The frontend's own texts of the page in ``language`` (English when the
    build has none), by their keys."""
    folder = static / "translations" / "config"
    for code in (language, "en"):
        files = [
            path
            for path in folder.glob(f"{code}-*.json")
            if re.fullmatch(rf"{re.escape(code)}-[0-9a-f]+\.json", path.name)
        ]
        if files:
            return _flat(json.loads(files[0].read_text(encoding="utf-8")))
    return {}


def _flat(node: Any, prefix: str = "") -> dict[str, str]:
    if isinstance(node, str):
        return {prefix: node} if prefix.startswith(_PAGE_STRINGS) else {}
    out: dict[str, str] = {}
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{prefix}.{key}" if prefix else key
            if _PAGE_STRINGS.startswith(path) or path.startswith(_PAGE_STRINGS):
                out.update(_flat(value, path))
    return out


def _frontend_inputs(hass: HomeAssistant, states: list[State]) -> dict[str, Any]:
    """The update states, their entity sources and registry rows as the
    frontend holds them."""
    ids = {state.entity_id for state in states}
    registry = er.async_get(hass)
    return {
        "states": {s.entity_id: json_loads(s.as_dict_json) for s in states},
        "sources": {
            entity_id: {"domain": info["domain"]}
            for entity_id, info in entity_sources(hass).items()
            if entity_id in ids
        },
        "registry": {
            entity_id: {"platform": entry.platform}
            for entity_id in ids
            if (entry := registry.async_get(entity_id)) is not None
        },
    }


def _page(build: FrontendBuild, data: dict[str, Any]) -> dict[str, Any]:
    module_id, expr = _page_expression(build)
    # The build's static files sit beside its modules, as card_page reads them.
    strings = _page_strings(build._dir.parent / "static", data["language"])
    page: dict[str, Any] = build.run_expression(
        module_id,
        expr,
        data["states"],
        data["sources"],
        data["registry"],
        {**strings, **data["titles"]},
        data["language"],
    )
    page.update(_check(build, list(data["states"].values()), strings))
    return page


async def updates_page(hass: HomeAssistant, states: list[State]) -> dict[str, Any]:
    """The page's groups of installable updates with what each group's button
    installs, its not-installable and skipped lists, and what its check asks
    and waits for."""
    data = _frontend_inputs(hass, states)
    domains = {
        *(source["domain"] for source in data["sources"].values()),
        *(row["platform"] for row in data["registry"].values()),
    }
    language = hass.config.language
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        titles = await async_get_translations(hass, language, "title", domains)
        data.update(titles=titles, language=language)
        try:
            return await hass.async_add_executor_job(_page, build, data)
        except ValueError as err:
            raise HomeAssistantError(str(err) or PAGE_NOT_FOUND) from err


def _installs(build: FrontendBuild, data: dict[str, Any]) -> dict[str, Any]:
    states = list(data["states"].values())
    toggle_module, toggle = _toggle_expression(build)
    sent_module, sent = _sent_expression(build)
    toggles = build.run_expression(
        toggle_module,
        toggle,
        states,
        data["sources"],
        data["components"],
        data["settings"],
        data["backup"],
    )
    requests = build.run_expression(sent_module, sent, states, toggles)
    disabled = _button_disabled(build, states)
    return {
        state["entity_id"]: {
            "button_disabled": off,
            "sends": {k: v for k, v in request.items() if k != "entity_id"},
        }
        for state, request, off in zip(states, requests, disabled, strict=True)
    }


async def _update_installs(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """What the update dialog's install sends for each entity, with its backup
    toggle as it loads or as ``backup`` switches it, and whether its install
    button is disabled."""
    from homeassistant.components.hassio.config_entry import async_get_update_options
    from homeassistant.components.update import DOMAIN

    wanted = set(msg["entity_ids"])
    states = [s for s in hass.states.async_all(DOMAIN) if s.entity_id in wanted]
    data = _frontend_inputs(hass, states)
    data["components"] = sorted(hass.config.components)
    data["settings"] = async_get_update_options(hass)
    data["backup"] = msg.get("backup")
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        try:
            installs = await hass.async_add_executor_job(_installs, build, data)
        except ValueError as err:
            raise HomeAssistantError(str(err) or DIALOG_NOT_FOUND) from err
    return {"installs": installs}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="update_installs",
        schema={
            vol.Required("entity_ids"): [str],
            vol.Optional("backup"): vol.Any(None, bool),
        },
        handler=_update_installs,
    ),
)
