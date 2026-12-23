"""The frontend's text and fixes for Core's statistics repairs, for
``ha_mcp_tools/statistics_issues``.

Core raises the sensor statistics repairs (``units_changed``,
``mean_type_changed``, ``state_class_removed``) without a description and not
fixable: the frontend's Repairs page opens its own statistics dialog for them.
This runs that dialog's code from the installed build, on a stand-in element:

* ``title`` and ``text``: the strings the dialog's ``render()`` asks for, each
  as ``{"text"}``, the string as the frontend ships it (an ICU message), with
  ``values`` when the dialog hands its formatter any. The message is passed
  on unformatted: the frontend's formatter runs on the page of
  ``card_page.py``, which this read does not build;
* ``description``: the Statistics tab's issue text,
  ``ui.panel.config.tools.tabs.statistics.issues.<type>``, with the issue's data
  as its values, as that tab passes them;
* ``fixes``: the WebSocket commands the dialog's own fix method sends for each
  of its choices, recorded instead of sent, with the choice's text.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.sensor.const import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor.recorder import STATISTICS_ISSUE_ID_PATTERN
from homeassistant.helpers import issue_registry as ir

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_build import _balanced_end
from .overview_insights import frontend_sources

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_PREFIX = "ui.panel.config.tools.tabs.statistics."
_DIALOG = "src/panels/config/tools/statistics/dialog-statistics-fix"
_ENTITY_NAME = "src/common/entity/compute_entity_name_display.ts"
NOT_FOUND = (
    "The installed frontend's statistics repair dialogs or their text were not "
    "found, so the statistics repairs carry no statistics_issue"
)

# The dialog's fix method run on a stand-in element: its hass records each
# command instead of sending it. The recorded call never settles, so the method
# stops at its first command, before its error and close handling; what it
# throws before that is rethrown.
_RECORD = (
    "(issue,choice)=>{const sent=[];let failed;"
    "const self={hass:{callWS:(m)=>{sent.push(m);return new Promise(()=>{})}},"
    "_params:{issue,fixedCallback(){},cancelCallback(){}},_action:choice,"
    "closeDialog(){}};(async function(){try METHOD catch(e){failed=e}}).call(self);"
    "if(failed)throw failed;return sent}"
)
# The dialog's render() run on a stand-in element: LIT, its import of lit, is a
# template tag that drops the markup, and localize records each string it is
# asked for. A name is recorded as the call that formats it.
_RENDER = (
    "(issue,states,strings)=>{const asked=[];"
    "const self={hass:{states,"
    "formatEntityName:(state,type)=>({entity_name:[state,type]}),"
    'localize:(key,values)=>{const text=strings[key]??"";'
    "asked.push({key,text,values});return text}},_params:{issue}};"
    "const tag=()=>null;"
    "((LIT)=>(function()METHOD).call(self))(new Proxy({},{get:()=>tag}));"
    "return asked}"
)
_LIT_TAG_RE = re.compile(r"([\w$]+)\.[\w$]+`")


def _method(body: str, head: str) -> str | None:
    """The block of the dialog class's method that starts with ``head``."""
    at = body.find(head + "{")
    if at < 0:
        return None
    brace = at + len(head)
    return body[brace : _balanced_end(body, brace)]


def _dialog(build: FrontendBuild, issue_type: str) -> tuple[str, str, str] | None:
    """The module of the dialog the Repairs page opens, with the expressions
    that render it and that run its fix."""
    # A type's own dialog has the type in its file name.
    for source, fix in (
        (f"{_DIALOG}-{issue_type.replace('_', '-')}.ts", "async _fixIssue()"),
        (f"{_DIALOG}.ts", "async _clearStatistics()"),
    ):
        module = build.module_at(source)
        if module is None:
            continue
        body = build.module_body(module)
        render, method = _method(body, "render()"), _method(body, fix)
        lit = _LIT_TAG_RE.search(render or "")
        if render is None or method is None or lit is None:
            return None
        return (
            module,
            _RENDER.replace("LIT", lit.group(1)).replace("METHOD", render),
            _RECORD.replace("METHOD", method),
        )
    return None


def statistics_strings(root: Path, language: str) -> dict[str, str]:
    """The statistics strings of the config translations, English under the
    language's own."""
    strings: dict[str, str] = {}
    for lang in dict.fromkeys(("en", language)):
        for path in (root / "static" / "translations" / "config").glob(
            f"{lang}-*.json"
        ):
            if re.fullmatch(re.escape(lang) + r"-[0-9a-f]+\.json", path.name):
                strings.update(
                    (key, value)
                    for key, value in json.loads(path.read_text("utf-8")).items()
                    if key.startswith(_PREFIX)
                )
    return strings


def _string(text: str, values: dict[str, Any] | None) -> dict[str, Any]:
    return {"text": text, "values": values} if values else {"text": text}


def _rendered(
    build: FrontendBuild,
    dialog: tuple[str, str, str],
    issue: dict[str, Any],
    strings: dict[str, str],
    sources: dict[str, Any],
) -> dict[str, dict[str, Any]] | None:
    """The dialog's strings for the type of ``issue``, by the last part of their
    key, in its order; None when the frontend's entity name rule is gone."""
    module, render, _ = dialog
    prefix = f"{_PREFIX}fix_issue.{issue['type']}."
    shown = {}
    for asked in build.run_expression(
        module, render, issue, sources["states"], strings
    ):
        if not asked["key"].startswith(prefix) or not asked["text"]:
            continue
        values = asked.get("values") or {}
        for key, value in values.items():
            if isinstance(value, dict) and "entity_name" in value:
                state, name_type = value["entity_name"]
                name = _entity_name(build, state, name_type, sources)
                if name is None:
                    return None
                values[key] = name
        shown[asked["key"].removeprefix(prefix)] = _string(asked["text"], values)
    return shown


def _entity_name(
    build: FrontendBuild, state: Any, name_type: Any, sources: dict[str, Any]
) -> str | None:
    """What ``hass.formatEntityName`` answers: the frontend builds it from this
    function and the registries."""
    module = build.module_at(_ENTITY_NAME)
    export = module and build.export_where(module, lambda d: ".separator??" in d)
    if not module or not export:
        return None
    name: str = build.run_export(module, export, state, name_type, sources)
    return name


def _fixes(
    build: FrontendBuild,
    dialog: tuple[str, str, str],
    issue: dict[str, Any],
    shown: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Each command the dialog sends, with the text of the choice that sends it."""
    module, _, record = dialog
    sent: list[dict[str, Any]] = []
    fixes = []
    for choice in (None, *shown):
        for command in build.run_expression(module, record, issue, choice):
            if command in sent:
                continue
            sent.append(command)
            fix = {
                "action": command["type"],
                "data": {k: v for k, v in command.items() if k != "type"},
            }
            if choice is not None:
                fix["label"] = shown[choice]
            fixes.append(fix)
    return fixes


def _statistics_issues(
    build: FrontendBuild,
    root: Path,
    language: str,
    issues: dict[str, dict[str, Any]],
    sources: dict[str, Any],
) -> dict[str, Any]:
    unavailable = {"status": "unavailable", "reason": NOT_FOUND}
    strings = statistics_strings(root, language)
    found = {}
    for issue_id, data in issues.items():
        issue = {"type": data["issue_type"], "data": data}
        dialog = _dialog(build, issue["type"])
        shown = dialog and _rendered(build, dialog, issue, strings, sources)
        if not dialog or not shown:
            return unavailable
        text = [s for key, s in shown.items() if key.startswith("info_text_")]
        fixes = _fixes(build, dialog, issue, shown)
        if "title" not in shown or not text or not fixes:
            # Every dialog has all three; a frontend that changed them is not read.
            return unavailable
        found[issue_id] = {"title": shown["title"], "text": text, "fixes": fixes}
        if description := strings.get(f"{_PREFIX}issues.{issue['type']}"):
            found[issue_id]["description"] = _string(description, data)
    return {"status": "available", "issues": found}


async def _read_statistics_issues(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    issues: dict[str, dict[str, Any]] = {
        issue.issue_id: dict(issue.data or {})
        for issue in ir.async_get(hass).issues.values()
        if issue.domain == SENSOR_DOMAIN
        and issue.issue_id in msg["issue_ids"]
        and STATISTICS_ISSUE_ID_PATTERN.match(issue.issue_id)
    }
    if not issues:
        return {"status": "available", "issues": {}}
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        import hass_frontend

        result: dict[str, Any] = await hass.async_add_executor_job(
            _statistics_issues,
            build,
            Path(hass_frontend.where()),
            hass.config.language,
            issues,
            frontend_sources(hass, {data["statistic_id"] for data in issues.values()}),
        )
    return result


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="statistics_issues",
        schema={vol.Required("issue_ids"): [str]},
        handler=_read_statistics_issues,
    ),
)
