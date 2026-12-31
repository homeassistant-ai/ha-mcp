"""Home Assistant's own Lovelace card definitions, from the frontend on disk (issue #2632).

Core stores dashboard config unchecked; the only definition of a card lives in
the frontend Core serves (the ``hass_frontend`` package). The card types are
those its card picker lists, and a card's fields are the forms its own editor
shows for a new card of that type, on a page host (``page_host``). What a
stored config's card and editor say of it comes from the dashboard page
(``card_page``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.json import json_bytes

from .card_page import CardCheck, CardToCheck
from .card_runtime import async_ensure_runtime
from .custom_cards import (
    CustomCards,
    PageCheck,
    async_get_custom_cards,
    custom_load_status,
)
from .frontend_build import FrontendBuild
from .frontend_text import frontend_strings
from .page_host import HostedPage, kept_page, nothing_asked
from .search_page import FrontendSearch

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State
    from homeassistant.helpers.area_registry import AreaEntry

_LOGGER = logging.getLogger(__name__)

# The frontend's source files of the card lookup, the card picker's lists and
# the card editor.
_CREATE = "src/panels/lovelace/create-element/create-card-element.ts"
_PICKER = "src/panels/lovelace/editor/lovelace-cards.ts"
_EDITOR = "src/panels/lovelace/editor/card-editor/hui-card-element-editor.ts"
# Every card's class and editor fit in it with what shown editors leave behind:
# the engine collects that at one and a half times what is in use.
_EDITORS_MEMORY = 256 * 1024 * 1024
_EDITORS_JS = r"""
// __asked counts the questions: an answer that comes after the next question
// was asked (the page is kept when one runs out of time) is dropped.
var __classOf = null, __stub = null, __asked = 0;
function __loadCards(p) {
  // The card lookup: of what its module exports, the one that answers a card
  // type with a promise.
  __classOf = __export(p.create, function (lookup) {
    var answer = lookup('ha-mcp-no-such-card');
    if (!answer || typeof answer.then !== 'function') return false;
    answer.then(null, __noop);
    return true;
  });
  // The card picker's two lists: the one with the entities card and the one
  // with the energy distribution card.
  return ['entities', 'energy-distribution'].reduce(function (types, known) {
    return types.concat(__export(p.picker, function (cards) {
      return Array.isArray(cards) && cards.some(function (card) { return card && card.type === known; });
    }).map(function (card) { return card.type; }));
  }, []);
}
// A new card's config, as the card picker makes one from the entities and
// areas there are, and what the card threw when it could not make one.
function __stubOf(p) {
  var mine = ++__asked;
  __stub = null;
  __classOf(p.type).then(function (card) {
    var made = {}, failed = null, hass = __hassFor(p, __shown);
    try {
      if (card.getStubConfig) made = card.getStubConfig(hass, Object.keys(hass.states), []);
    } catch (e) { failed = e; made = {}; }
    return Promise.resolve(made).then(null, function (e) { failed = e; return {}; }).then(function (stub) {
      if (mine === __asked) __stub = { config: Object.assign({ type: p.type }, stub),
        failed: failed ? String(failed && failed.message || failed) : null };
    });
  }, function (error) {
    if (mine === __asked) __stub = { unknown: String(error && error.message || error) };
  });
}
function __stubbed() { return __stub; }
// The keys the card's editor takes: its own check of a config reads each one,
// so a config that reports what is read of it lists them. None when the editor
// does not take the config, which stops the check part-way.
var __taken = null;
function __takenOf(p) {
  var mine = ++__asked;
  __taken = null;
  __classOf(p.type).then(function (card) {
    var keys = [];
    var config = new Proxy(p.config, { get: function (target, key) {
      if (typeof key === 'string' && !(key in Object.prototype) && keys.indexOf(key) < 0) keys.push(key);
      return target[key];
    } });
    // The card's editor, by whichever of the card API's three ways it has one.
    var checked = function (editor) {
      if (!editor || !editor.assertConfig) return null;
      editor.assertConfig(config);
      return keys;
    };
    if (card.getConfigEditor) return Promise.resolve(card.getConfigEditor()).then(checked);
    if (card.getConfigElement) return Promise.resolve(card.getConfigElement()).then(function (editor) {
      editor.hass = __hassFor(p, __shown);
      editor.setConfig(config);
      return keys;
    });
    return Promise.resolve(card.getConfigForm && card.getConfigForm()).then(checked);
  }).then(function (keys) {
    if (mine === __asked) __taken = { keys: keys && keys.length ? keys : null };
  }, function (e) {
    if (mine === __asked) __taken = { keys: null, failed: String(e && e.message || e) };
  });
}
function __takenRead() { return __taken; }
// The forms the editor shows; a form inside another one is that form's own.
function __formsIn(root) {
  return (root ? Array.from(root.querySelectorAll('*')) : []).reduce(function (found, element) {
    return found.concat(element.localName === 'ha-form' ? [element] : __formsIn(element.shadowRoot));
  }, []);
}
function __field(form, item) {
  var field = JSON.parse(JSON.stringify(item, function (key, value) {
    return typeof value === 'function' ? undefined : value; }));
  var label = form.computeLabel && form.computeLabel(item);
  var help = form.computeHelper && form.computeHelper(item);
  if (typeof label === 'string' && label) field.label = label;
  if (typeof help === 'string' && help) field.description = help;
  if (Array.isArray(item.schema)) field.schema = item.schema.map(function (child) {
    return __field(form, child); });
  return field;
}
function __shownFields() {
  return __formsIn(__page.shadowRoot).reduce(function (fields, form) {
    return fields.concat((form.schema || []).map(function (item) { return __field(form, item); }));
  }, []);
}
// What the editor's alerts say: a warning in place of its form, or beside it.
function __shownAlerts() {
  return __all(__page.shadowRoot, 'ha-alert').reduce(function (lines, alert) {
    return lines.concat(__all(alert, 'li').map(__words));
  }, []).filter(Boolean);
}
function __tabs() {
  return __all(__page.shadowRoot, 'ha-tab-group-tab').map(function (tab) {
    return tab.getAttribute('panel'); });
}
function __openTab(name) {
  __within(__page.shadowRoot, 'ha-tab-group').dispatchEvent(
    new CustomEvent('wa-tab-show', { detail: { name: name } }));
}
"""
_I18N = "ui.panel.lovelace.editor.card."
_MAX_WARNINGS = 20
# Leave room for save/readback and transport within the 30-second command wait.
CARD_WORK_SECONDS = 20.0
# How long a save or describe waits for the custom-card refresh.
CUSTOM_WAIT_SECONDS = 5.0
# How long a save checks cards on the dashboard page.
CARD_CHECK_SECONDS = 5.0
# What a card throws because the page is not a browser (a missing API) says
# nothing about its config, and a TypeError can be either: these are reported
# as inconclusive. A runaway card the time limit cuts off never gets here:
# QuickJS interrupts are uncatchable, and that card does not answer.
_SANDBOX_ERRORS = frozenset(
    {"ReferenceError", "RangeError", "SyntaxError", "InternalError"}
)
_INCONCLUSIVE_ERRORS = _SANDBOX_ERRORS | {"TypeError"}
_NOT_CHECKED = "Cards were not checked: "
_STARTING = _NOT_CHECKED + "card checking is still starting; try the save again"


@dataclass(frozen=True, slots=True)
class NewCard:
    """A card as the card picker makes it, and its editor."""

    config: dict[str, Any]
    # Every top-level key the editor's check of a config reads; None when the
    # card has no check or the check rejects the new card.
    options: list[str] | None
    # The fields of the forms the editor shows, tab by tab.
    fields: list[dict[str, Any]]
    # What the card threw making its config, and what the editor's alerts say.
    alerts: list[str]


def _named(states: dict[str, Any], config: Any) -> dict[str, Any]:
    """The ``states`` of the entities ``config`` names."""
    if isinstance(config, dict):
        config = list(config.values())
    if isinstance(config, list):
        return {k: v for item in config for k, v in _named(states, item).items()}
    return (
        {config: states[config]} if isinstance(config, str) and config in states else {}
    )


class _CardEditors(HostedPage):
    """The frontend's card picker lists and its card editor."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, _CREATE, _PICKER, _EDITOR, memory=_EDITORS_MEMORY)
        try:
            self.load(_EDITORS_JS)
            self.picked: list[str] = self.call(
                "__loadCards",
                {"create": self.module(_CREATE), "picker": self.module(_PICKER)},
            )
            # The build's static files sit beside its modules.
            self._strings = frontend_strings(build.root, "en", "lovelace")
        except BaseException:
            self.close()
            raise

    def new_card(
        self, card_type: str, states: dict[str, Any], areas: dict[str, Any]
    ) -> NewCard | None:
        """A new card of the type as the card picker makes one from ``states``
        and ``areas`` (the frontend's ``hass.states`` and ``hass.areas``), and
        what its editor shows for it; None for a type the frontend does not
        have."""
        hass = {
            "states": states,
            "areas": areas,
            "config": {"components": []},
            "language": "en",
        }
        # The picker's hass has the page's texts; a card asks Core nothing here.
        self._answer = nothing_asked
        self.localize("en", self._strings)
        asked = {"type": card_type, "hass": hass, "language": "en"}
        self.call("__stubOf", asked)
        self.settle()
        stub = self.call("__stubbed")
        if stub is None:  # still loading: the page is kept for the next call
            raise TimeoutError(f"the {card_type} card did not answer in time")
        if "unknown" in stub:
            return None
        config: dict[str, Any] = stub["config"]
        self.call("__takenOf", {**asked, "config": config})
        self.settle()
        checked = self.call("__takenRead")
        if checked is None:
            raise TimeoutError(f"the {card_type} card's editor did not answer in time")
        taken = checked["keys"]
        self.show(
            "hui-card-element-editor",
            {**hass, "states": _named(states, config)},
            nothing_asked,
            self._strings,
            value=config,
            lovelace={"views": []},
        )
        fields: list[dict[str, Any]] = self.call("__shownFields")
        for tab in self.call("__tabs")[1:]:
            self.call("__openTab", tab)
            self.settle()
            fields += self.call("__shownFields")
        alerts: list[str] = self.call("__shownAlerts")
        # The editor shows in an alert what its check of the config threw.
        said = dict.fromkeys(
            filter(None, [stub["failed"], checked.get("failed"), *alerts])
        )
        return NewCard(config, taken, fields, list(said))


class CardDefinitions(FrontendBuild):
    """Card types, forms and validators from one installed frontend build."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.search = FrontendSearch(self)
        self._strings = _load_strings(root)
        if not {f"{_I18N}entities.name", f"{_I18N}tile.name"} <= self._strings.keys():
            raise ValueError("The frontend names no cards")

    def editors[T](self, run: Callable[[_CardEditors], T]) -> T:
        return kept_page(self, _CardEditors).use(
            time.monotonic() + CARD_WORK_SECONDS, run
        )

    def card_types(self) -> list[dict[str, Any]]:
        """The cards the frontend's card picker lists, with the names it gives
        them."""
        return [
            {
                "type": card_type,
                "name": self._strings.get(f"{_I18N}{card_type}.name"),
                "description": self._strings.get(f"{_I18N}{card_type}.description"),
            }
            for card_type in sorted(self.editors(lambda page: page.picked))
        ]

    def describe(
        self,
        card_type: str,
        states: dict[str, Any] | None = None,
        areas: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """The card type as the frontend's card picker and editor show it for
        ``states`` and ``areas``, as the frontend's ``hass`` holds them."""
        card = self.editors(
            lambda page: page.new_card(card_type, states or {}, areas or {})
        )
        if card is None:
            return None
        described: dict[str, Any] = {
            "type": card_type,
            "name": self._strings.get(f"{_I18N}{card_type}.name"),
            "description": self._strings.get(f"{_I18N}{card_type}.description"),
            # The config the card picker starts a new card with.
            "new_card": card.config,
            # None when the editor shows no form: it edits conditions or child
            # cards, or shows a warning instead (``warnings``).
            "fields": card.fields or None,
        }
        if card.options is not None:
            described["options"] = card.options
        if card.alerts:
            described["warnings"] = card.alerts
        return described

    def validate(
        self,
        config: dict[str, Any],
        custom: CustomCards | None = None,
        *,
        unavailable: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        states: dict[str, Any] | None = None,
        hold_seconds: float | None = None,
    ) -> list[str]:
        """What the frontend shows for each card: its error card and its visual
        editor's warnings and errors; then inconclusive notices; then the cards
        that were not checked: without ``custom`` (``unavailable`` says why),
        on a resource that did not load, not answering, or past the time budget
        (by ``clock``). A save that waited past ``deadline`` for the page
        checks no card. ``states``: the state objects the frontend's
        ``hass.states`` holds for the card editors (``config_states``).
        ``hold_seconds``: how long ``custom`` keeps its runtimes afterwards."""
        partial_paths: set[str] = set()
        found = [
            (path, card)
            for path, card in _cards(config, partial_paths)
            if path not in partial_paths or _type_written(card)
        ]
        paths = [path for path, _ in found]
        positions = [
            (path, CardToCheck(card, path in partial_paths, _inside(paths, index)))
            for index, (path, card) in enumerate(found)
        ]
        warnings: list[str] = []
        not_checked: list[str] = []
        if not positions:
            pass
        elif custom is None:
            not_checked.append(unavailable or _unavailable(None))
        else:
            report = _page_report(
                self, custom, config, positions, clock, deadline, states, hold_seconds
            )
            if report is None:
                not_checked.append(
                    _unavailable("the dashboard page could not run them")
                )
            else:
                warnings = report.found
                # Inconclusive checks and unanswered editors are coverage too.
                not_checked = [*report.notices(), *report.not_checked()]
        if len(warnings) > _MAX_WARNINGS:
            more = len(warnings) - _MAX_WARNINGS
            noun = "diagnostic" if more == 1 else "diagnostics"
            warnings = [*warnings[:_MAX_WARNINGS], f"...and {more} more card {noun}"]
        # Coverage is independent of the diagnostic cap: never hide what was
        # not checked.
        return [*warnings, *not_checked]


def _type_written(card: dict[str, Any]) -> bool:
    """A custom card's child whose type is written out, not left to the
    parent's templates: the frontend looks that type up."""
    card_type = card.get("type")
    return (
        isinstance(card_type, str) and "${" not in card_type and "[[[" not in card_type
    )


def _inside(paths: list[str], index: int) -> int:
    """How many of the ``paths`` behind the one at ``index`` stand in it."""
    end = index + 1
    while end < len(paths) and paths[end].startswith(f"{paths[index]}."):
        end += 1
    return end - index - 1


def _unavailable(reason: str | None) -> str:
    detail = f" ({reason})" if reason else ""
    return f"{_NOT_CHECKED}card checking is unavailable{detail}"


class _Group:
    """Cards that share one notice: how many, and the first one's path."""

    def __init__(self) -> None:
        self.first: dict[Any, str] = {}
        self.count: dict[Any, int] = {}

    def add(self, key: Any, path: str) -> None:
        self.first.setdefault(key, path)
        self.count[key] = self.count.get(key, 0) + 1

    def where(self, key: Any, card_type: str) -> str:
        path, count = self.first[key], self.count[key]
        if count == 1:
            return f"{path} ({card_type})"
        return f"{card_type} ({count} cards; first at {path})"


def _page_report(
    build: FrontendBuild,
    custom: CustomCards,
    config: dict[str, Any],
    positions: list[tuple[str, CardToCheck]],
    clock: Callable[[], float],
    deadline: float | None,
    states: dict[str, Any] | None,
    hold_seconds: float | None,
) -> _PageReport | None:
    """The page's answer for each card, or ``None`` when the page could not
    check them (``deadline``: ``CustomCards.check_cards``)."""
    try:
        page: PageCheck = custom.check_cards(
            build,
            config,
            [card for _, card in positions],
            CARD_CHECK_SECONDS,
            clock,
            deadline,
            states,
            hold_seconds,
        )
    except Exception:
        _LOGGER.debug("The dashboard page could not check cards", exc_info=True)
        return None
    report = _PageReport(page)
    for (path, (card, *_)), result in zip(positions, page.cards, strict=True):
        report.add(path, card, result)
    return report


# Why the check ended before it reached a card, by the card's state.
_NOT_REACHED = {"unchecked": "time budget", "no_room": "memory budget"}


class _PageReport:
    """The page's answers turned into what the frontend reports for each card
    (its error card, its editor's errors and warnings under the frontend's
    headings), grouped notices, and the cards that were not checked."""

    def __init__(self, page: PageCheck) -> None:
        self._page = page
        self.found: list[str] = []
        self._not_reached = _Group()
        self._inconclusive = _Group()
        self._editorless = _Group()
        self._unloaded = _Group()
        self._unanswered = _Group()

    def add(self, path: str, card: dict[str, Any], result: CardCheck) -> None:
        card_type = str(card.get("type"))
        if result.state in _NOT_REACHED:
            self._not_reached.add(_NOT_REACHED[result.state], path)
            return
        if result.state == "unanswered":
            self._unanswered.add(None, path)
            return
        where = f"{path} ({card_type})" if isinstance(card.get("type"), str) else path
        error = result.error
        if error is None:
            pass
        elif error.defined is False and self._page.not_loaded:
            # A resource that did not load may define it.
            self._unloaded.add(None, path)
        elif error.exception in _INCONCLUSIVE_ERRORS:
            self._inconclusive.add((card_type, error.exception, error.message), path)
        else:
            self.found.append(f"{where}: {error.message}")
        editor = result.editor
        if editor is not None and editor.exception is not None:
            name, message = editor.exception
            if name in _INCONCLUSIVE_ERRORS:
                # The editor needs what the page lacks; its messages are no
                # verdict on the config.
                self._inconclusive.add((card_type, name, message), path)
                editor = None
        if editor is not None:
            headings = self._page.headings
            self.found.extend(
                f"{where}: {headings['error']}: {m}" for m in editor.errors
            )
            self.found.extend(
                f"{where}: {headings['warning']}: {m}" for m in editor.warnings
            )
        if result.editor_unchecked is not None:
            self._editorless.add((card_type, result.editor_unchecked), path)

    def notices(self) -> list[str]:
        """Inconclusive checks and visual editors that were not checked."""
        inconclusive, editorless = self._inconclusive, self._editorless
        notices = [
            f"{inconclusive.where(key, key[0])}: configuration check inconclusive "
            f"({key[1]}: {key[2]}); this may reflect an unavailable browser API, "
            "so it does not establish invalid configuration"
            for key in inconclusive.first
        ]
        notices.extend(
            f"{editorless.where(key, key[0])}: the card's visual editor "
            f"was not checked: {key[1]}"
            for key in editorless.first
        )
        return notices

    def not_checked(self) -> list[str]:
        """The cards that were not checked, and why."""
        lines = []
        if self._unloaded.first:
            resources = "; ".join(
                f"{r} ({why})" for r, why in self._page.not_loaded.items()
            )
            count = self._unloaded.count[None]
            noun, it = ("custom card", "it") if count == 1 else ("custom cards", "them")
            lines.append(
                f"{count} {noun} not checked (first at {self._unloaded.first[None]}): "
                "these resources did not load on the dashboard page and may define "
                f"{it}: {resources}"
            )
        if self._unanswered.first:
            count = self._unanswered.count[None]
            noun, pronoun = ("card", "it") if count == 1 else ("cards", "they")
            lines.append(
                f"{count} {noun} not checked: {pronoun} did not answer in the "
                f"dashboard page (first at {self._unanswered.first[None]})"
            )
        for why, first in self._not_reached.first.items():
            count = self._not_reached.count[why]
            noun = "card" if count == 1 else "cards"
            lines.append(f"{count} {noun} not checked ({why}), first at {first}")
        return lines


def _load_strings(root: Path) -> dict[str, str]:
    """The English lovelace strings (card names, descriptions, field help)."""
    for path in (root / "static" / "translations" / "lovelace").glob("en-*.json"):
        if re.fullmatch(r"en-[0-9a-f]+\.json", path.name):
            data = json.loads(path.read_text(encoding="utf-8"))
            return {k: v for k, v in data.items() if k.startswith(_I18N)}
    return {}


def _walk_card(
    path: str,
    card: Any,
    found: list[tuple[str, dict[str, Any]]],
    depth: int = 0,
    *,
    container: bool = False,
    partial: bool = False,
    type_only: set[str] | None = None,
) -> None:
    """Collect card positions by the search walk's discovery heuristic (common
    container keys, not a frontend contract). A custom card's children, which
    that card may fill in or template before the frontend sees them, go in
    ``type_only``: only their type is looked up."""
    if not isinstance(card, dict) or depth > 50:
        return
    if not container or "type" in card:
        found.append((path, card))
        if partial and type_only is not None:
            type_only.add(path)
    nested_partial = partial or str(card.get("type", "")).startswith("custom:")
    children = card.get("cards")
    for i, child in enumerate(children if isinstance(children, list) else []):
        _walk_card(
            f"{path}.cards[{i}]",
            child,
            found,
            depth + 1,
            partial=nested_partial,
            type_only=type_only,
        )
    # entity-filter's ``card`` is skipped: the parent fills in its
    # ``entities``, so the card as written is not what the frontend creates.
    if (
        card.get("type") == "conditional"
        or str(card.get("type", "")).startswith("custom:")
        or container
    ):
        _walk_card(
            f"{path}.card",
            card.get("card"),
            found,
            depth + 1,
            partial=nested_partial,
            type_only=type_only,
        )
    # Match the search walk's named containers; field wrappers are not cards.
    for key in ("custom_fields", "states"):
        named = card.get(key)
        if isinstance(named, dict):
            for name, child in named.items():
                if isinstance(name, str):
                    _walk_card(
                        f"{path}.{key}[{json.dumps(name)}]",
                        child,
                        found,
                        depth + 1,
                        container=key == "custom_fields",
                        partial=nested_partial,
                        type_only=type_only,
                    )


def _cards(
    config: dict[str, Any], type_only: set[str] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Every card position the frontend renders, nested stacks included."""
    found: list[tuple[str, dict[str, Any]]] = []
    views = config.get("views")
    for v, view in enumerate(views if isinstance(views, list) else []):
        if not isinstance(view, dict):
            continue
        header = view.get("header")
        if isinstance(header, dict):
            _walk_card(
                f"views[{v}].header.card",
                header.get("card"),
                found,
                type_only=type_only,
            )
        cards = view.get("cards")
        for i, card in enumerate(cards if isinstance(cards, list) else []):
            _walk_card(f"views[{v}].cards[{i}]", card, found, type_only=type_only)
        sections = view.get("sections")
        for s, section in enumerate(sections if isinstance(sections, list) else []):
            cards = section.get("cards") if isinstance(section, dict) else None
            for i, card in enumerate(cards if isinstance(cards, list) else []):
                _walk_card(
                    f"views[{v}].sections[{s}].cards[{i}]",
                    card,
                    found,
                    type_only=type_only,
                )
    return found


_definitions: CardDefinitions | None = None
_build_task: asyncio.Task[CardDefinitions | None] | None = None
_build_failed_at: float | None = None
_build_error: Exception | None = None
# How long a command waits for the frontend index that is being built.
INDEX_WAIT_SECONDS = 15
BUILD_RETRY_SECONDS = 600


def reset_card_definitions_state() -> None:
    """Clear the process cache between isolated component lifecycles."""
    global _definitions, _build_task, _build_failed_at, _build_error
    _definitions = None
    _build_task = None
    _build_failed_at = None
    _build_error = None


def _build() -> CardDefinitions:
    import hass_frontend

    return CardDefinitions(hass_frontend.where())


async def async_get_definitions(
    hass: HomeAssistant, timeout: float | None = None
) -> CardDefinitions | None:
    """Share the frontend index; retry failed initialization after a cooldown."""
    global _build_task, _definitions
    if _definitions is not None:
        return _definitions
    task = _build_task
    if (
        task is not None
        and task.done()
        and _build_failed_at is not None
        and time.monotonic() - _build_failed_at >= BUILD_RETRY_SECONDS
    ):
        task = None
    if task is None:

        async def _run() -> CardDefinitions | None:
            global _build_failed_at, _build_error
            try:
                await async_ensure_runtime(hass)
                built = await hass.async_add_executor_job(_build)
            except Exception as err:
                # A failure affects advice, never integration startup.
                _LOGGER.warning("Card definitions are unavailable", exc_info=True)
                _build_failed_at, _build_error = time.monotonic(), err
                return None
            _build_failed_at = _build_error = None
            return built

        task = _build_task = hass.async_create_background_task(
            _run(), "ha_mcp_tools card definitions"
        )
    try:
        _definitions = await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        return None
    return _definitions


async def async_frontend_build(
    hass: HomeAssistant, timeout: float = INDEX_WAIT_SECONDS
) -> CardDefinitions:
    """The shared frontend index for a command that runs the frontend's own
    code. A failed build raises its error, one still running TimeoutError."""
    definitions = await async_get_definitions(hass, timeout=timeout)
    if definitions is not None:
        return definitions
    if _build_error is not None and _build_task is not None and _build_task.done():
        raise HomeAssistantError(
            str(_build_error) or type(_build_error).__name__
        ) from _build_error
    raise TimeoutError


def _starting(status: dict[str, Any]) -> bool:
    """The card index or the custom-card refresh is still being built."""
    building = _build_task is not None and not _build_task.done()
    return building or status["state"] == "loading"


def frontend_states(states: Iterable[State]) -> dict[str, Any]:
    """``states`` as the frontend's ``hass.states`` holds them."""
    return {state.entity_id: json.loads(state.as_dict_json) for state in states}


def frontend_areas(areas: Iterable[AreaEntry]) -> dict[str, Any]:
    """``areas`` as the frontend's ``hass.areas`` holds them: Core's own rows."""
    return {area.id: json.loads(json_bytes(area.json_fragment)) for area in areas}


def config_states(hass: HomeAssistant, config: Any) -> dict[str, Any]:
    """The state objects of the entities ``config`` names, as the frontend's
    ``hass.states`` holds them: a card editor reads its entity's there."""
    states: dict[str, Any] = {}
    pending = [config]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and (state := hass.states.get(value)):
            states[state.entity_id] = json.loads(state.as_dict_json)
    return states


async def async_card_warnings(
    hass: HomeAssistant, config: dict[str, Any], hold_minutes: int | None = None
) -> list[str]:
    """Advisory warnings for a saved dashboard; never fails the write.
    ``hold_minutes``: how long the dashboard page and the card sandboxes are
    kept for the next save."""
    if not _cards(config):
        return []
    custom: CustomCards | None = None
    deadline = time.monotonic() + CARD_WORK_SECONDS
    try:
        async with asyncio.timeout(CARD_WORK_SECONDS):
            definitions = await async_get_definitions(hass, timeout=INDEX_WAIT_SECONDS)
            if definitions is None:
                status = custom_load_status(None)
                if _starting(status):
                    return [_STARTING]
                return [
                    _unavailable("the frontend's card definitions could not be read")
                ]
            custom = await async_get_custom_cards(
                hass, timeout=CUSTOM_WAIT_SECONDS, inspect=False
            )
            unavailable = None
            if custom is None:
                status = custom_load_status(None)
                unavailable = (
                    _STARTING
                    if _starting(status)
                    else _unavailable(status.get("reason"))
                )
            warnings: list[str] = await hass.async_add_executor_job(
                partial(
                    definitions.validate,
                    config,
                    custom,
                    unavailable=unavailable,
                    deadline=deadline,
                    states=config_states(hass, config),
                    hold_seconds=hold_minutes and hold_minutes * 60,
                )
            )
            return warnings
    except TimeoutError:
        if _starting(custom_load_status(custom)):
            return [_STARTING]
        return [
            f"{_NOT_CHECKED}checking them took longer than {CARD_WORK_SECONDS:g} seconds"
        ]
    except Exception:
        _LOGGER.warning("Card validation failed", exc_info=True)
        return [_unavailable("the check failed; see the Home Assistant log")]
