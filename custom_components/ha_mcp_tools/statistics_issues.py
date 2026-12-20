"""The frontend's text and fixes for Core's statistics repairs, for
``ha_mcp_tools/statistics_issues``.

Core raises the sensor statistics repairs (``units_changed``,
``mean_type_changed``, ``state_class_removed``) without a description and not
fixable: the frontend's Repairs page opens its own statistics dialog for them.
This reads, from the installed build:

* which repairs the page treats so: ``sensor`` issues whose translation key is
  in the frontend's list of statistics issue types;
* ``description``: the Statistics tab's issue text,
  ``ui.panel.config.tools.tabs.statistics.issues.<type>``, filled from the
  issue's data as that tab fills it;
* ``title``: the dialog's ``fix_issue.<type>.title``; ``text``: its numbered
  ``info_text_<n>`` paragraphs, filled where the issue's data has the
  placeholder;
* ``fixes``: the WebSocket commands the dialog's own fix method sends for each
  of its choices, recorded instead of sent, with the choice's text.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from . import card_definitions as cd
from .frontend_build import _balanced_end

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

WS_STATISTICS_ISSUES = "ha_mcp_tools/statistics_issues"
CAPABILITY = "statistics_issues"
_PREFIX = "ui.panel.config.tools.tabs.statistics."
# The module of the recorder statistics helpers, which also lists the types.
_HELPERS_MARKERS = ("recorder/clear_statistics", "recorder/update_statistics_metadata")
_TYPES_MARKER = '"units_changed"'
# A type with a dialog of its own names its title key literally; the shared
# dialog builds the key from the type.
_SHARED_DIALOG = ("fix_issue.${", "async _clearStatistics(")
NOT_FOUND = (
    "The installed frontend's statistics repair dialogs or their text were not "
    "found, so the statistics repairs carry no statistics_issue"
)

# The dialog's fix method run on a stand-in element: its hass records each
# command instead of sending it. The recorded call never settles, so the method
# stops at its first command, before its error and close handling.
_RECORD = (
    "(issue,choice)=>{const sent=[];"
    "const self={hass:{callWS:(m)=>{sent.push(m);return new Promise(()=>{})}},"
    "_params:{issue,fixedCallback(){},cancelCallback(){}},_action:choice,"
    "closeDialog(){}};(METHOD).call(self);return sent}"
)


def _method(body: str, name: str) -> str:
    """The async method ``name`` of a dialog class, as a function expression."""
    brace = body.index("{", body.index(f"async {name}(){{"))
    return "async function()" + body[brace : _balanced_end(body, brace)]


def _types(build: FrontendBuild) -> list[str] | None:
    module = build.module_containing(*_HELPERS_MARKERS)
    if module is None:
        return None
    # The export is the list behind a check of the chunk it runs in.
    lists = [
        found.group(0)
        for definition in build.export_definitions(module).values()
        if _TYPES_MARKER in definition
        and (found := re.search(r"\[[^\]]*\]", definition))
    ]
    return json.loads(lists[0]) if len(lists) == 1 else None


def _dialog(build: FrontendBuild, issue_type: str) -> tuple[str, str] | None:
    """The module and fix method of the dialog the Repairs page opens."""
    for markers, method in (
        ((f'fix_issue.{issue_type}.title"', "async _fixIssue("), "_fixIssue"),
        (_SHARED_DIALOG, "_clearStatistics"),
    ):
        if module := build.module_containing(*markers):
            return module, _method(build.module_body(module), method)
    return None


def _fill(text: str, values: dict[str, Any]) -> str:
    # shortcut: plain {name} arguments and '' only, which is all these strings
    # use; a plural, select or number format would stay as written.
    filled = re.sub(
        r"\{(\w+)\}",
        lambda m: str(values[m.group(1)]) if m.group(1) in values else m.group(0),
        text,
    )
    return filled.replace("''", "'")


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


def _fixes(
    build: FrontendBuild,
    dialog: tuple[str, str],
    issue: dict[str, Any],
    strings: dict[str, str],
    key: str,
) -> list[dict[str, Any]]:
    """Each command the dialog sends, with the text of the choice that sends it;
    ``key`` is the prefix of the dialog's strings."""
    module, method = dialog
    choices = [None, *(k[len(key) :] for k in strings if k.startswith(key))]
    sent: list[dict[str, Any]] = []
    fixes = []
    for choice in choices:
        for command in build.run_expression(
            module, _RECORD.replace("METHOD", method), issue, choice
        ):
            if command in sent:
                continue
            sent.append(command)
            fix = {
                "action": command["type"],
                "data": {k: v for k, v in command.items() if k != "type"},
            }
            if choice is not None:
                fix["label"] = _fill(strings[key + choice], issue["data"])
            fixes.append(fix)
    if not fixes:
        # Every statistics dialog has a fix: none means the stand-in no longer
        # runs it.
        raise HomeAssistantError(
            f"The frontend's {issue['type']} dialog sent no command"
        )
    return fixes


def _statistics_issues(
    build: FrontendBuild, root: Path, language: str, issues: dict[str, Any]
) -> dict[str, Any]:
    types = _types(build)
    if types is None:
        return {"status": "unavailable", "reason": NOT_FOUND}
    strings = statistics_strings(root, language)
    if not strings:
        return {"status": "unavailable", "reason": NOT_FOUND}
    found = {}
    for issue_id, (translation_key, data) in issues.items():
        # The Repairs page reads the type from the issue's data.
        if translation_key not in types or "issue_type" not in data:
            continue
        issue = {"type": data["issue_type"], "data": data}
        dialog = _dialog(build, issue["type"])
        if dialog is None:
            return {"status": "unavailable", "reason": NOT_FOUND}
        dialog_key = f"{_PREFIX}fix_issue.{issue['type']}."
        title = strings.get(f"{dialog_key}title")
        # shortcut: what the dialog's render() fills itself stays as in the
        # data or as written ({name}, the units of units_changed, the mean
        # types' names); upgrade once the engine can run that render().
        text = [
            _fill(paragraph, data)
            for key, paragraph in strings.items()
            if re.fullmatch(re.escape(dialog_key) + r"info_text_\d+", key)
        ]
        if not (title and text):
            # Every dialog has both; a frontend that renamed them is not read.
            return {"status": "unavailable", "reason": NOT_FOUND}
        row = {
            "title": title,
            "text": text,
            "description": _fill(
                strings.get(f"{_PREFIX}issues.{issue['type']}", ""), data
            ),
            "fixes": _fixes(build, dialog, issue, strings, dialog_key),
        }
        found[issue_id] = {key: value for key, value in row.items() if value}
    return {"status": "available", "issues": found}


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers."""

    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        issues = {
            issue.issue_id: (issue.translation_key, dict(issue.data or {}))
            for issue in ir.async_get(hass).issues.values()
            if issue.domain == "sensor" and issue.active
        }
        if not issues:
            return {"result": {"status": "available", "issues": {}}}
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            import hass_frontend

            result: dict[str, Any] = await hass.async_add_executor_job(
                _statistics_issues,
                build,
                Path(hass_frontend.where()),
                hass.config.language,
                issues,
            )
        return {"result": result}

    def do_statistics_issues(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {vol.Required("type"): WS_STATISTICS_ISSUES},
            do_statistics_issues,
            prep,
        )
    ]
