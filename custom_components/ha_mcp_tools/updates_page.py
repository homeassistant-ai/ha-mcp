"""The Updates page and the update dialog, as the installed frontend shows them.

Settings > System > Updates and an update's more-info dialog are shown on a page
host (``page_host``) with Core's data, and used as a user does: the page's lists
are read, its buttons are clicked, and the service calls those make are recorded
instead of sent.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.translation import async_get_translations

from . import card_definitions as cd
from .component_command import ComponentCommand
from .frontend_text import frontend_strings
from .overview_insights import frontend_sources
from .page_host import CoreAnswers, HostedPage, core_answers, kept_page

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant, State

    from .frontend_build import FrontendBuild

# The frontend's source files of the page and the dialog.
PAGE_SOURCE = "src/panels/config/core/ha-config-section-updates.ts"
DIALOG_SOURCE = "src/dialogs/more-info/controls/more-info-update.ts"
# Where the frontend keeps the page's own texts (its group titles).
_PAGE_STRINGS = "ui.panel.config.updates."
_UPDATES_JS = r"""
function __cards() {
  return __all(__page.shadowRoot, 'ha-card').map(function (card) {
    var list = __within(card, 'ha-config-updates');
    if (!list) return null;
    return { title: card.querySelector('.title').textContent.trim(),
      ids: list.updateEntities.map(function (entity) { return entity.entity_id; }),
      button: __within(card, 'ha-button') };
  }).filter(Boolean);
}
function __pageLists() {
  var lists = { groups: [], skipped: [], not_installable: [] };
  __cards().forEach(function (card) {
    // Below its groups the page lists these two, by a title with their count.
    var other = ['skipped', 'not_installable'].filter(function (name) {
      return card.title === __localize('ui.panel.config.updates.title_' + name, { count: card.ids.length });
    })[0];
    if (other) lists[other] = card.ids;
    // Home Assistant's own group has no button, and so no key to press it by.
    else lists.groups.push({ key: card.button ? card.button.group.key : card.title,
      title: card.title, show_update_button: !!card.button, entity_ids: card.ids });
  });
  return lists;
}
function __installAll() {
  __acting();
  return __cards().filter(function (card) { return card.button; }).map(function (card) {
    __called = [];
    __click(card.button);
    return { key: card.button.group.key,
      installs: __called.length ? __called[0].data.entity_id : [] };
  });
}
function __showSkipped() {
  __within(__page.shadowRoot, 'ha-dropdown').dispatchEvent(new CustomEvent('wa-select',
    { detail: { item: { value: 'show_skipped' } } }));
}
// The page's timers, held until they are run one by one, the shortest first.
var __held = [], __setTimeout = null;
function __check() {
  __acting();
  __called = []; __dialogs = []; __held = []; __setTimeout = globalThis.setTimeout;
  globalThis.setTimeout = function (run, delay) { __held.push({ run: run, delay: delay || 0 }); return __held.length; };
  __click(__page.shadowRoot.querySelector('[slot="toolbar-icon"] > ha-icon-button'));
}
function __checkStep() {
  if (__subscribed && __held.length) {
    __held.sort(function (a, b) { return a.delay - b.delay; });
    var next = __held.shift();
    next.run();
    return { delay: next.delay };
  }
  globalThis.setTimeout = __setTimeout;
  var alert = __dialogs.length ? __dialogs[0].dialogParams : null;
  return { delay: null, asks: __called.length ? __called[0].data.entity_id : [],
    alert: alert ? { title: alert.title, text: alert.text } : null };
}
function __switchBackup(on) {
  __acting();
  var toggle = __within(__page.shadowRoot, 'ha-switch');
  if (!toggle) return;
  toggle.checked = on;
  toggle.dispatchEvent(new Event('change'));
}
function __install() {
  __acting();
  var found = null;
  __all(__page.shadowRoot, 'ha-button').forEach(function (button) {
    __called = [];
    __click(button);
    __called.forEach(function (call) {
      if (call.service === 'install') found = { sends: call.data,
        button_disabled: !!(button.disabled || button.loading) };
    });
  });
  return found;
}
"""


def _shown(hass: HomeAssistant, states: list[State]) -> dict[str, Any]:
    ids = {state.entity_id for state in states}
    return {
        **frontend_sources(hass, ids),
        "config": hass.config.as_dict(),
        "language": hass.config.language,
    }


class _UpdatesPage(HostedPage):
    """The Updates page, kept between reads."""

    def __init__(self, build: FrontendBuild, source: str | None = None) -> None:
        super().__init__(build, source or PAGE_SOURCE)
        try:
            self.load(_UPDATES_JS)
        except BaseException:
            self.close()
            raise


class _UpdateDialog(_UpdatesPage):
    """An update's dialog, kept between reads."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, DIALOG_SOURCE)


def _use[P: HostedPage, T](
    build: FrontendBuild, page: type[P], run: Callable[[P], T]
) -> T:
    return kept_page(build, page).use(time.monotonic() + cd.CARD_WORK_SECONDS, run)


def _refused(page: HostedPage) -> None:
    """The error of what the page asked and got no answer to: it goes on without
    one, such as with its backup toggle off."""
    if refused := page.call("__refusals"):
        raise ValueError("; ".join(refused))


def _page(
    build: FrontendBuild,
    answers: CoreAnswers,
    shown: dict[str, Any],
    titles: dict[str, str],
) -> dict[str, Any]:
    # The build's static files sit beside its modules, as card_page reads them.
    texts = frontend_strings(build.root, shown["language"], "config")
    strings = {k: v for k, v in texts.items() if k.startswith(_PAGE_STRINGS)}

    def read(page: _UpdatesPage) -> dict[str, Any]:
        page.show("ha-config-section-updates", shown, answers, {**strings, **titles})
        # The page lists the updates without what Core refuses it, such as
        # Supervisor's info, as in a browser; not without a list it shows.
        refused: list[str] = page.call("__refusals")
        if page.call("__listRefusals"):
            raise ValueError("; ".join(refused))
        lists = page.call("__pageLists")
        installs = {row["key"]: row["installs"] for row in page.call("__installAll")}
        page.settle()
        page.call("__showSkipped")
        page.settle()
        with_skipped = page.call("__pageLists")
        page.call("__check")
        page.settle()
        waited = 0.0
        while (step := page.call("__checkStep"))["delay"] is not None:
            waited = step["delay"] / 1000
            page.settle()
        return {
            "groups": [
                {
                    **group,
                    "button_installs": installs.get(group["key"], group["entity_ids"]),
                }
                for group in lists["groups"]
            ],
            "not_installable": lists["not_installable"],
            "not_installable_with_skipped": with_skipped["not_installable"],
            "refused": refused,
            "skipped": with_skipped["skipped"],
            "check_asks": step["asks"],
            "check_alert": step["alert"],
            "check_wait": waited,
        }

    return _use(build, _UpdatesPage, read)


async def updates_page(
    hass: HomeAssistant, context: Context, states: list[State]
) -> dict[str, Any]:
    """The page's groups of installable updates with what each group's button
    installs (all of a group without one), its not-installable and skipped
    lists, and what its check asks and waits for."""
    shown = _shown(hass, states)
    domains = {row["platform"] for row in shown["entities"].values()} | {
        source["domain"]
        for entity_id, source in entity_sources(hass).items()
        if entity_id in shown["states"]
    }
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        titles = await async_get_translations(hass, shown["language"], "title", domains)
        answers = await core_answers(hass, context)
        try:
            return await hass.async_add_executor_job(
                _page, build, answers, shown, titles
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            answers.close()


def _installs(
    build: FrontendBuild,
    answers: CoreAnswers,
    shown: dict[str, Any],
    backup: bool | None,
) -> dict[str, Any]:
    def read(page: _UpdateDialog) -> dict[str, Any]:
        installs = {}
        for entity_id, state in shown["states"].items():
            page.show("more-info-update", shown, answers, stateObj=state)
            _refused(page)
            if backup is not None:
                page.call("__switchBackup", backup)
                page.settle()
            # The dialog has no install button for an update it cannot install.
            found = page.call("__install") or {"sends": {}, "button_disabled": True}
            found["sends"].pop("entity_id", None)
            installs[entity_id] = found
        return installs

    return _use(build, _UpdateDialog, read)


async def _update_installs(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """What the update dialog's install sends for each entity, with its backup
    toggle as it loads or as ``backup`` switches it, and whether its install
    button is disabled."""
    from homeassistant.components.update import DOMAIN

    wanted = set(msg["entity_ids"])
    states = [s for s in hass.states.async_all(DOMAIN) if s.entity_id in wanted]
    shown = _shown(hass, states)
    async with asyncio.timeout(cd.CARD_WORK_SECONDS):
        build = await cd.async_frontend_build(hass)
        answers = await core_answers(hass, msg["ha_mcp_context"])
        try:
            installs = await hass.async_add_executor_job(
                _installs, build, answers, shown, msg.get("backup")
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            answers.close()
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
