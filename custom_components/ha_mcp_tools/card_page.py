"""A dashboard page of the installed frontend, where a saved dashboard's cards
are created the way the dashboard creates them (issue #3407).

The frontend shows a card through its own ``createCardElement``: it runs the
card's ``setConfig`` and, when that throws, shows an error card with the
message. A card may also read the dashboard it is on: button-card finds its
``button_card_templates`` on the frontend's ``hui-root``, which holds the
dashboard. This page loads those frontend modules from the installed build
(``frontend_build``) and the dashboard's resource files into one QuickJS
context over linkedom, puts a ``hui-root`` holding the saved dashboard where
the frontend has it, and creates each card with the frontend's own function.
A save warns about the error card the frontend would show.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from .card_runtime import JsRuntime
from .custom_cards import DOM_JS, MAX_SOURCE_BYTES
from .frontend_build import _ENGINE_JS

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

PAGE_MEMORY = 128 * 1024 * 1024
# Set before the first resource file loads, so every call from then on runs
# under it. Only the frontend's own modules load without it: they read chunks
# from Python, which QuickJS refuses under a time limit.
CALL_SECONDS = 5
# A card's visual editor answers within this, so editors that never return
# cannot use up the time a save gives all its cards.
EDITOR_SECONDS = 0.5
_SETTLE_JOBS = 50_000
_SETTLE_SECONDS = 10.0
# A timer that schedules itself again (a card's polling loop) would otherwise
# keep a resource's load running for all of ``_SETTLE_SECONDS``.
_SETTLE_TIMER_ROUNDS = 100
# A built-in card whose editor every frontend loads: the page proves with it
# that the frontend's card editor works.
_PROBE_TYPE = "entities"

_PAGE_JS = (
    DOM_JS
    + _ENGINE_JS
    + r"""
var __root = null, __create = null, __classOf = null, __errors = [];
var __hass = null, __editor = null;
var __preloaded = {}, __typed = null;
function __customTag(type) {
  return typeof type === 'string' && type.indexOf('custom:') === 0 ? type.slice(7) : null;
}
function __errorCard(el, thrown, defined) {
  return { message: el._config ? String(el._config.message) : '',
    exception: thrown ? String(thrown.name) : null, defined: defined };
}
function page(op, p) {
  try {
    if (op === 'eval') { (0, eval)(p); return {}; }
    if (op === 'boot') {
      __bootDom();
      // QuickJS has no Intl: the frontend installs its own polyfills onto it.
      if (typeof Intl === 'undefined') globalThis.Intl = {};
      // The frontend's modules read its own static files (locale data).
      globalThis.fetch = function (url) {
        var body = __static(String(url));
        return Promise.resolve({ ok: body !== null, status: body === null ? 404 : 200,
          json: function () { return Promise.resolve(JSON.parse(body)); },
          text: function () { return Promise.resolve(body); } });
      };
      // The frontend logs what a card threw before it shows the error card.
      console.error = function () {
        for (var i = 0; i < arguments.length; i++) {
          var a = arguments[i];
          if (a && typeof a === 'object' && 'message' in a) __errors.push(a);
        }
      };
      return {};
    }
    if (op === 'require') { req(String(p)); return {}; }
    if (op === 'pump') {
      var fs = __timers; __timers = [];
      fs.forEach(function (f) { try { f(); } catch (e) {} });
      return { value: fs.length };
    }
    if (op === 'host') {
      // createCardElement makes an error card of a type no frontend has;
      // getCardElementClass answers it with a promise.
      var mod = req(String(p.create));
      Object.keys(mod).forEach(function (k) {
        var f = mod[k], out;
        if (typeof f !== 'function') return;
        try { out = f({ type: 'ha-mcp-no-such-card' }); } catch (e) { return; }
        if (out && typeof out.then === 'function') { out.then(null, function () {}); __classOf = f; }
        else if (out && out.localName === 'hui-error-card') __create = f;
      });
      req(String(p.root));
      // Where the frontend keeps hui-root, which cards look up.
      var ha = document.createElement('home-assistant');
      document.body.appendChild(ha);
      var main = document.createElement('home-assistant-main');
      ha.attachShadow({ mode: 'open' }).appendChild(main);
      var drawer = document.createElement('ha-drawer');
      main.attachShadow({ mode: 'open' }).appendChild(drawer);
      var resolver = document.createElement('partial-panel-resolver');
      drawer.appendChild(resolver);
      var panel = document.createElement('ha-panel-lovelace');
      resolver.appendChild(panel);
      __root = document.createElement('hui-root');
      panel.attachShadow({ mode: 'open' }).appendChild(__root);
      return { value: { create: !!__create, class_of: !!__classOf,
        root: !!customElements.get('hui-root') } };
    }
    if (op === 'editors') {
      // The frontend's card editor, and its localize over its own English strings.
      req(String(p.editor));
      var strings = req(String(p.localize));
      var compute = Object.keys(strings).map(function (k) { return strings[k]; }).filter(
        function (f) { return typeof f === 'function' && String(f).indexOf('_localizationCache') >= 0; })[0];
      compute(document.createElement('div'), 'en', { en: JSON.parse(__static(p.strings)) }).then(
        function (localize) { __hass = { localize: localize, language: 'en', locale: { language: 'en' } }; });
      return {};
    }
    if (op === 'headings') {
      return { value: { warning: __hass.localize('ui.errors.config.visual_editor_not_supported'),
        error: __hass.localize('ui.errors.config.configuration_error') } };
    }
    if (op === 'dashboard') {
      __root.lovelace = { config: p, rawConfig: p, editMode: false, mode: 'storage' };
      return {};
    }
    if (op === 'preload') {
      p.forEach(function (t) {
        try { __classOf(t).then(null, function () {}); } catch (e) {}
        var editor = document.createElement('hui-card-element-editor');
        editor.hass = __hass;
        editor.value = { type: t };
        __preloaded[t] = editor;
      });
      return {};
    }
    if (op === 'probe') {
      var probe = __preloaded[p];
      return { value: !!(probe && probe._configElement) };
    }
    if (op === 'check') {
      __errors = [];
      var tag = __customTag(p.type);
      var el = __create(p);
      if (!el || el.localName !== 'hui-error-card') return { value: null };
      var thrown = __errors.length ? __errors[__errors.length - 1] : null;
      return { value: __errorCard(el, thrown, tag === null ? null : !!customElements.get(tag)) };
    }
    if (op === 'type') {
      // A custom card's child: is its type one the frontend has?
      __typed = null;
      var custom = __customTag(p);
      if (custom !== null) {
        __typed = { error: customElements.get(custom) ? null
          : __errorCard(__create({ type: p }), null, false) };
        return {};
      }
      __classOf(p).then(function () { __typed = { error: null }; }, function (e) {
        __typed = { error: { message: String(e && e.message),
          exception: e && e.name ? String(e.name) : null, defined: null } };
      });
      return {};
    }
    if (op === 'typed') return { value: __typed };
    if (op === 'edit') {
      // The card's visual editor, as the dashboard editor opens it.
      __editor = document.createElement('hui-card-element-editor');
      __editor.hass = __hass;
      __editor.value = p;
      return {};
    }
    if (op === 'edited') {
      // An editor that did not load is no verdict on the config.
      var e = __editor;
      return { value: e && e._configElement ? { warnings: e._warnings || [],
        errors: e._errors || [] } : null };
    }
    return { error: 'unknown op' };
  } catch (e) {
    return { error: String(e) };
  }
}
"""
)


class EditorHeadings(TypedDict):
    """The frontend's headings above a card editor's warnings and errors."""

    warning: str
    error: str


@dataclass(frozen=True)
class ErrorCard:
    """The error card the frontend shows in a card's place."""

    message: str
    # The name of the error the card threw, if it threw one.
    exception: str | None
    # Whether a custom card's element is defined; ``None`` for a built-in card.
    defined: bool | None


@dataclass(frozen=True)
class EditorAnswer:
    """What the card's visual editor shows: its warnings and its errors."""

    warnings: list[str]
    errors: list[str]


@dataclass(frozen=True)
class CardCheck:
    """The page's answer for one card.

    ``unchecked``: the time budget ran out before it. ``unanswered``: the
    page's call for it failed (now or for an earlier card of its type).
    """

    state: Literal["checked", "unchecked", "unanswered"]
    error: ErrorCard | None = None
    editor: EditorAnswer | None = None
    # False when the card's visual editor did not answer within its limit.
    editor_answered: bool = True


class CardToCheck(NamedTuple):
    """A card position: ``type_only`` for a custom card's child, which that
    card fills in before the frontend sees it, so only its type is looked up."""

    config: dict[str, Any]
    type_only: bool = False


def _error_card(value: dict[str, Any] | None) -> ErrorCard | None:
    if value is None:
        return None
    return ErrorCard(str(value["message"]), value["exception"], value["defined"])


class CardPage(JsRuntime):
    """The frontend's card modules and a dashboard's resource files in one page."""

    def __init__(
        self,
        build: FrontendBuild,
        dom: str,
        resources: list[tuple[Path, bool]],
        types: frozenset[str],
    ) -> None:
        """``types``: the built-in card types to load before any resource runs."""
        super().__init__("page", _PAGE_JS)
        self.build = build
        self._static = build._dir.parent / "static"
        self.skipped: dict[Path, str] = {}
        self.types = types | {_PROBE_TYPE}
        self._unresponsive: set[str] = set()
        self._editorless: set[str] = set()
        try:
            self.headings: EditorHeadings = self._prepare(dom, resources)
        except BaseException:
            self.close()
            raise

    def _prepare(self, dom: str, resources: list[tuple[Path, bool]]) -> EditorHeadings:
        self._context_call("set_memory_limit", PAGE_MEMORY)
        self._context_call("add_callable", "__chunk", self.build._chunk_source)
        self._context_call("add_callable", "__static", self._static_file)
        markers = {
            "intl": ("__haNativeTimeZone",),
            "create": ('"entity-button"', '"alarm-panel":()=>'),
            "root": (')("hui-root")',),
            "editor": (')("hui-card-element-editor")',),
            "localize": ("_localizationCache", "Translation error: "),
        }
        modules = {k: self.build.module_containing(*m) for k, m in markers.items()}
        if None in modules.values():
            missing = [k for k, v in modules.items() if v is None]
            raise ValueError(f"the frontend build has no {', '.join(missing)} module")
        for step, payload in (
            ("eval", dom),
            ("boot", None),
            ("require", modules["intl"]),
        ):
            self._run(step, payload)
        self._settle_page()
        host = self._run("host", {"create": modules["create"], "root": modules["root"]})
        if not all(host.values()):
            raise ValueError(f"the frontend's card creation did not load: {host}")
        strings = next(
            p
            for p in (self._static / "translations").glob("en-*.json")
            if re.fullmatch(r"en-[0-9a-f]+\.json", p.name)
        )
        self._run(
            "editors",
            {
                "editor": modules["editor"],
                "localize": modules["localize"],
                "strings": f"/static/translations/{strings.name}",
            },
        )
        self._settle_page()
        headings: EditorHeadings = self._run("headings", None)
        # The dashboard's built-in card types and their editors load now:
        # the frontend's ``_lazyCreate`` returns a bare placeholder for a type
        # not yet defined, and a chunk loads through Python, which QuickJS
        # refuses once the time limit is set.
        self._run("preload", sorted(self.types))
        self._settle_page()
        if not self._run("probe", _PROBE_TYPE):
            raise ValueError("the frontend's card editor did not load")
        self._context_call("set_time_limit", CALL_SECONDS)
        for path, module in resources:
            self._load(path, module)
        return headings

    def _load(self, path: Path, module: bool) -> None:
        try:
            with path.open("rb") as stream:
                source = stream.read(MAX_SOURCE_BYTES + 1)
            if len(source) > MAX_SOURCE_BYTES:
                self.skipped[path] = "source size limit"
                return
            if module:
                self._context_call("module", source.decode("utf-8"))
            else:
                self._run("eval", source.decode("utf-8"))
            self._settle_page()
        except Exception:
            self.skipped[path] = "resource could not run in the dashboard page"
            _LOGGER.debug("Dashboard resource %s did not load", path, exc_info=True)

    def check(
        self,
        config: dict[str, Any],
        cards: Sequence[CardToCheck],
        seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> list[CardCheck]:
        """What the frontend shows for each card of the dashboard ``config``:
        the error card ``createCardElement`` puts in its place (``None`` when
        the card is created) and its visual editor's warnings and errors
        (``None`` when no editor loads). A ``type_only`` card is only looked up
        (``getCardElementClass``, or for a ``custom:`` type its element).

        A card is ``unchecked`` once ``seconds`` have passed by ``clock``, and
        ``unanswered`` when the page's call for it, or for an earlier card of
        its type, failed."""
        self._run("dashboard", config)
        deadline = clock() + seconds
        results: list[CardCheck] = []
        for card, type_only in cards:
            card_type = str(card.get("type"))
            if clock() >= deadline:
                results.append(CardCheck("unchecked"))
                continue
            if card_type in self._unresponsive:
                results.append(CardCheck("unanswered"))
                continue
            try:
                error = self._look_up(card_type) if type_only else self._create(card)
            except Exception:
                _LOGGER.debug("Card %s did not answer", card_type, exc_info=True)
                self._unresponsive.add(card_type)
                results.append(CardCheck("unanswered"))
                continue
            editor = None if type_only else self._edit(card)
            results.append(
                CardCheck(
                    "checked",
                    error,
                    editor,
                    editor_answered=card_type not in self._editorless,
                )
            )
        return results

    def _create(self, card: dict[str, Any]) -> ErrorCard | None:
        return _error_card(self._run("check", card))

    def _look_up(self, card_type: str) -> ErrorCard | None:
        self._run("type", card_type)
        self._run_jobs(CALL_SECONDS)
        typed = self._run("typed", None)
        if typed is None:
            raise TimeoutError(f"the frontend did not look up card type {card_type}")
        return _error_card(typed["error"])

    def _edit(self, card: dict[str, Any]) -> EditorAnswer | None:
        """The visual editor's answer, within a shorter limit: an editor that
        does not answer in time is not asked again, and the card's own verdict
        stands."""
        card_type = str(card.get("type"))
        if card_type in self._editorless:
            return None
        self._context_call("set_time_limit", EDITOR_SECONDS)
        try:
            self._run("edit", card)
            self._run_jobs(EDITOR_SECONDS)
            edited = self._run("edited", None)
        except Exception:
            _LOGGER.debug("Card editor %s did not answer", card_type, exc_info=True)
            self._editorless.add(card_type)
            return None
        finally:
            self._context_call("set_time_limit", CALL_SECONDS)
        if edited is None:
            return None
        return EditorAnswer(
            [str(w) for w in edited["warnings"]], [str(e) for e in edited["errors"]]
        )

    def _static_file(self, url: str) -> str | None:
        path = url.split("://", 1)[-1]
        path = path[path.find("/") :] if "://" in url else path
        path = path.split("?", 1)[0]
        if not path.startswith("/static/"):
            return None
        target = (self._static / path[len("/static/") :]).resolve()
        if not target.is_relative_to(self._static.resolve()) or not target.is_file():
            return None
        return target.read_text(encoding="utf-8")

    def _run(self, op: str, payload: Any) -> Any:
        answer = self._js(op, payload)
        if "error" in answer:
            raise ValueError(answer["error"])
        return answer.get("value")

    def _run_jobs(self, seconds: float) -> None:
        """Run the page's queued promises, not its timers (cards' own)."""
        deadline = time.monotonic() + seconds
        jobs = 0
        while jobs < _SETTLE_JOBS and time.monotonic() < deadline:
            if not self._context_call("execute_pending_job"):
                return
            jobs += 1

    def _settle_page(self) -> None:
        self._settle(_SETTLE_SECONDS, _SETTLE_JOBS, _SETTLE_TIMER_ROUNDS)
