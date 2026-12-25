"""The energy meters Settings > Energy suggests, for ``ha_mcp_tools/energy_suggestions``.

From Home Assistant 2026.12, Settings > Energy lists the meters that are not in
the Energy dashboard yet. Only the frontend decides which, so its Energy page is
shown on a page host (``page_host``) with Core's data, tab by tab, and the
suggestions are read from it. ``editors`` names the editor and the field each
suggested slot fills, from the page's own "Add" links. Dismissals belong to each
Home Assistant user's own Settings > Energy, so this read reports the list of the
account the connection runs as and never changes it.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from yarl import URL

from . import card_definitions as cd
from .component_command import ComponentCommand
from .overview_insights import frontend_sources
from .page_host import CoreAnswers, HostedPage, core_answers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

SOURCE = "src/panels/config/energy/ha-config-energy.ts"
_PREFIX = "/config/energy"
_ENERGY_JS = r"""
function __tabs() {
  return __within(__page.shadowRoot, 'hass-tabs-subpage').tabs.map(function (tab) { return tab.path; });
}
function __openTab(route) { __page.route = route; }
function __suggestionCard() { return __within(__page.shadowRoot, 'ha-energy-suggestions'); }
function __showDismissed(shown) {
  var card = __suggestionCard();
  if (card) card.showDismissed = shown;
}
function __showMore() {
  var card = __suggestionCard();
  if (card) card.shadowRoot.querySelectorAll('.items-container > ha-button').forEach(__click);
}
function __suggested() {
  var card = __suggestionCard();
  if (!card) return [];  // no meters are suggested for this tab's resource
  var failed = card.shadowRoot.querySelector('ha-alert');
  if (failed) throw new Error('the suggestions did not load: ' + __refused.join('; '));
  return Array.from(card.shadowRoot.querySelectorAll('button')).map(function (button) {
    return button.suggestion; });
}
function __pickSlot(p) {
  var row = __suggestionCard().shadowRoot.querySelectorAll('.suggestion')[p.row];
  var picker = row.querySelector('ha-select');
  if (picker) picker.dispatchEvent(new CustomEvent('selected', { detail: { value: p.slot } }));
}
function __addLink(row) {
  return __suggestionCard().shadowRoot.querySelectorAll('.suggestion')[row].querySelector('ha-button').href;
}
"""


def _editor(link: str, statistic_id: str) -> dict[str, str]:
    """What an "Add" link opens: ``<tab>/<kind>/new?<field>=<statistic_id>``."""
    url = URL(link)
    fields = [name for name, value in url.query.items() if value == statistic_id]
    if len(fields) != 1 or url.parent.name == "":
        raise ValueError(f"the Energy page adds a meter by another link: {link}")
    return {"kind": url.parent.name, "stat": fields[0]}


def _suggest(
    build: FrontendBuild, answers: CoreAnswers, shown: dict[str, Any]
) -> dict[str, Any]:
    page = HostedPage(build, SOURCE)
    try:
        page.load(_ENERGY_JS)
        route = {"prefix": _PREFIX, "path": "/electricity"}
        page.show("ha-config-energy", shown, answers, route=route)
        page.handed("hass-tabs-subpage", "tabs", "path")  # or says why it is not shown
        suggestions: list[dict[str, Any]] = []
        dismissed: list[str] = []
        editors: dict[str, dict[str, str]] = {}
        for path in page.call("__tabs"):
            page.call("__openTab", {**route, "path": path.removeprefix(_PREFIX)})
            page.settle()
            page.call("__showDismissed", False)
            page.settle()
            page.call("__showMore")
            page.settle()
            listed = page.call("__suggested")
            for row, suggestion in enumerate(listed):
                for slot in suggestion["slots"]:
                    if slot not in editors:
                        page.call("__pickSlot", {"row": row, "slot": slot})
                        page.settle()
                        editors[slot] = _editor(
                            page.call("__addLink", row), suggestion["statisticId"]
                        )
            page.call("__showDismissed", True)
            page.settle()
            ids = {suggestion["statisticId"] for suggestion in listed}
            dismissed += [
                suggestion["statisticId"]
                for suggestion in page.call("__suggested")
                if suggestion["statisticId"] not in ids
            ]
            suggestions += listed
    finally:
        page.close()
    return {
        "status": "available",
        "suggestions": suggestions,
        "dismissed": dismissed,
        "editors": editors,
    }


async def _energy_suggestions(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    context = msg["ha_mcp_context"]
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        shown = {
            **frontend_sources(hass, set(hass.states.async_entity_ids())),
            "config": hass.config.as_dict(),
            "language": hass.config.language,
        }
        answers = await core_answers(hass, context)
        try:
            result = await hass.async_add_executor_job(_suggest, build, answers, shown)
        except ValueError as err:
            # The preferences read beside this one stands without the suggestions.
            return {
                "status": "unavailable",
                "reason": f"No meter suggestions from Settings > Energy: {err}",
            }
        finally:
            answers.close()
    user = await hass.auth.async_get_user(context.user_id)
    result["dismissed_by"] = user.name if user else None
    return result


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="energy_suggestions",
        schema={},
        handler=_energy_suggestions,
    ),
)
