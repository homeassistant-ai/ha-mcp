"""The frontend's text and fixes for Core's statistics repairs, for
``ha_mcp_tools/statistics_issues``.

Core raises the sensor statistics repairs (``units_changed``,
``mean_type_changed``, ``state_class_removed``) without a description and not
fixable: the frontend's Repairs page opens its own statistics dialog for them.
That page is shown on a page host (``page_host``), the repair is clicked, and the
dialog it opens is read: its ``title`` and ``text``, and as ``fixes`` the
WebSocket commands its button would send for each of its choices, with the
choice's ``label``. The commands are recorded, not sent.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.components.sensor.const import DOMAIN as SENSOR_DOMAIN
from homeassistant.components.sensor.recorder import STATISTICS_ISSUE_ID_PATTERN
from homeassistant.helpers import issue_registry as ir

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_text import frontend_strings
from .overview_insights import frontend_sources
from .page_host import CoreAnswers, HostedPage, core_answers, kept_page

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

SOURCE = "src/panels/config/repairs/ha-config-repairs.ts"
_REPAIRS_JS = r"""
function __clickRepair() {
  __click(__within(__page.shadowRoot, 'ha-list-item-button'));
}
function __choices() {
  return __all(__dialog.shadowRoot, 'ha-radio-option').map(function (option) {
    return { value: option.getAttribute('value'), label: __words(option) }; });
}
function __choose(value) {
  var choices = __within(__dialog.shadowRoot, 'ha-radio-group');
  choices.value = value;
  choices.dispatchEvent(new Event('change'));
}
function __fix() {
  __acting();
  __click(__dialog.shadowRoot.querySelector('ha-button[slot="primaryAction"]'));
}
function __fixCommands() { return __unsent; }
"""


class _NotShown(ValueError):
    """The installed frontend opens no statistics dialog that can be read."""


def _open(
    page: HostedPage,
    answers: CoreAnswers,
    shown: dict[str, Any],
    strings: dict[str, str],
    issue: dict[str, Any],
) -> dict[str, Any]:
    """The texts of the dialog the Repairs page opens for ``issue``."""
    page.show("ha-config-repairs", shown, answers, strings, repairsIssues=[issue])
    page.call("__clickRepair")
    page.settle()
    if not page.call("__openDialog"):
        raise _NotShown("the Repairs page opens no dialog")
    page.settle()
    texts: dict[str, Any] | None = page.call("__dialogTexts")
    if not texts or not texts["title"] or not texts["text"]:
        raise _NotShown("; ".join(page.call("__refusals")) or "the dialog is empty")
    return texts


def _fix(page: HostedPage) -> dict[str, Any]:
    """The command the dialog's button would send."""
    page.call("__fix")
    page.settle()
    commands = page.call("__fixCommands")
    if len(commands) != 1:
        raise _NotShown(f"its button sends {len(commands)} commands")
    command = commands[0]
    return {
        "action": command["type"],
        "data": {k: v for k, v in command.items() if k != "type"},
    }


class _RepairsPage(HostedPage):
    """The Repairs page, kept: a click on a repair opens its dialog."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, SOURCE)
        try:
            self.load(_REPAIRS_JS)
        except BaseException:
            self.close()
            raise


def _statistics_issues(
    build: FrontendBuild,
    answers: CoreAnswers,
    shown: dict[str, Any],
    issue_ids: list[str],
) -> dict[str, Any]:
    # The build's static files sit beside its modules, as card_page reads them.
    strings = frontend_strings(build.root, shown["language"], "config")
    listed = json.loads(answers(json.dumps({"type": "repairs/list_issues"})))
    rows: dict[str, dict[str, Any]] = {}

    def read(page: _RepairsPage) -> dict[str, Any]:
        found = {}
        # One the Repairs page no longer lists has no dialog to read.
        for issue_id in filter(rows.__contains__, issue_ids):
            texts = _open(page, answers, shown, strings, rows[issue_id])
            fixes = []
            for choice in page.call("__choices") or [None]:
                if choice:
                    _open(page, answers, shown, strings, rows[issue_id])
                    page.call("__choose", choice["value"])
                    page.settle()
                label = {"label": choice["label"]} if choice else {}
                fixes.append({**_fix(page), **label})
            found[issue_id] = {
                "title": texts["title"],
                "text": texts["text"],
                "fixes": fixes,
            }
        return found

    try:
        if "error" in listed:  # Core's refusal, or its timeout
            raise ValueError(listed["error"].get("message") or listed["error"]["code"])
        rows.update(
            (row["issue_id"], row)
            for row in listed["result"]["issues"]
            if row["domain"] == SENSOR_DOMAIN
        )
        found = kept_page(build, _RepairsPage).use(
            time.monotonic() + cd.CARD_WORK_SECONDS, read
        )
    except ValueError as err:
        return {
            "status": "unavailable",
            "reason": (
                "The statistics repairs carry no statistics_issue: the installed "
                f"frontend's dialog for them could not be read ({err})"
            ),
        }
    return {"status": "available", "issues": found}


async def _read_statistics_issues(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    issues = {
        issue.issue_id: (issue.data or {}).get("statistic_id")
        for issue in ir.async_get(hass).issues.values()
        if issue.domain == SENSOR_DOMAIN
        and issue.issue_id in msg["issue_ids"]
        and STATISTICS_ISSUE_ID_PATTERN.match(issue.issue_id)
    }
    if not issues:
        return {"status": "available", "issues": {}}
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        shown = {
            **frontend_sources(hass, {str(i) for i in issues.values()}),
            "config": hass.config.as_dict(),
            "language": hass.config.language,
        }
        answers = await core_answers(hass, msg["ha_mcp_context"])
        try:
            result: dict[str, Any] = await hass.async_add_executor_job(
                _statistics_issues, build, answers, shown, list(issues)
            )
        finally:
            answers.close()
    return result


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="statistics_issues",
        schema={vol.Required("issue_ids"): [str]},
        handler=_read_statistics_issues,
    ),
)
