"""A dashboard page of the installed frontend, where a saved dashboard's cards
are created the way the dashboard creates them (issue #3407).

The frontend shows a card through its own ``createCardElement``: it runs the
card's ``setConfig`` and, when that throws, shows an error card with the
message. A card may also read the dashboard it is on: button-card finds its
``button_card_templates`` on the frontend's ``hui-root``, which holds the
dashboard. This page loads those frontend modules from the installed build
(``frontend_build``) and the dashboard's resource files into one QuickJS
context over core-js and linkedom (``page_scripts``), puts a ``hui-root``
holding the saved dashboard where the frontend has it, and creates each card
with the frontend's own function.
A save warns about the error card the frontend would show.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from .card_files import CardFileRuntime, CardFiles, SourceTooLarge, mtime
from .card_runtime import SPARE_MEMORY, JsRuntime, compiled_size
from .custom_cards import DOM_JS, MAX_SOURCE_BYTES
from .frontend_build import ENGINE_JS

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

# A page's cards and what its shown editors leave behind, which the engine
# collects at one and a half times what is in use: with 27 large card files loaded
# that was 148 MB, so the engine never got to collect below 222. The dashboard
# page's limit is ``SPARE_MEMORY`` higher: once it holds this much, it loads no
# further resource and checks no further card.
PAGE_MEMORY = 256 * 1024 * 1024
# A page that holds more than this after a save has too little left for the next.
_REUSABLE_MEMORY = PAGE_MEMORY * 85 // 100
_NO_ROOM = "the dashboard page is full"
# Set before the first resource file loads, so every call from then on runs
# under it. Only the frontend's own modules load without it: they read chunks
# from Python, which QuickJS refuses under a time limit.
CALL_SECONDS = 5
# A card's visual editor answers within this, so editors that never return
# cannot use up the time a save gives all its cards. One that loads files has
# ``CALL_SECONDS``.
EDITOR_SECONDS = 0.5
# All of a dashboard's resource files load within this, so slow or looping
# ones cannot hold the page (and the saves waiting for it) for longer.
RESOURCES_SECONDS = 10.0
_OUT_OF_TIME = "the dashboard page ran out of time to load it"
_DID_NOT_ANSWER = "it did not answer in the dashboard page"
_UNFINISHED = "resource did not finish loading in the dashboard page"
_SETTLE_JOBS = 50_000
_SETTLE_SECONDS = 10.0
# The built-in editors a dashboard needs load once per page, and one job of
# theirs can take seconds on a slow board (the clock editor builds its time
# zone list from the polyfilled ``Intl``). A page whose editors did not load is
# not kept, so each save would start over; they get longer than a resource.
_PRELOAD_SECONDS = 30.0
# A timer that schedules itself again (a card's polling loop) would otherwise
# keep a resource's load running for all of ``_SETTLE_SECONDS``.
_SETTLE_TIMER_ROUNDS = 100
# A built-in card whose editor every frontend loads: the page proves with it
# that the frontend's card editor works.
_PROBE_TYPE = "entities"
# Every page loads this first: it installs the frontend's ``Intl`` polyfills.
_INTL = "src/common/datetime/resolve-time-zone.ts"
LOCALIZE = "src/common/translations/localize.ts"
# The source files of the frontend modules the dashboard page loads.
_SOURCES = {
    "create": "src/panels/lovelace/create-element/create-card-element.ts",
    "root": "src/panels/lovelace/hui-root.ts",
    "editor": "src/panels/lovelace/editor/card-editor/hui-card-element-editor.ts",
    "localize": LOCALIZE,
}

_PAGE_JS = (
    DOM_JS
    + ENGINE_JS
    + r"""
var __root = null, __create = null, __classOf = null, __errors = [];
var __hass = null, __editor = null, __editing = null, __thrown = [];
var __preloaded = {}, __typed = null;
// What each element was configured with, and the configs an element was built for.
var __configs = new WeakMap(), __built = new WeakSet();
function __customTag(type) {
  return typeof type === 'string' && type.indexOf('custom:') === 0 ? type.slice(7) : null;
}
// What a card's or editor's setConfig and getConfigElement threw: the
// frontend's editor shows only the message, and the error's name tells a
// browser API the page lacks from a rejected config.
function __watch(c) {
  if (typeof c !== 'function') return;
  var p = c.prototype;
  if (p && typeof p.setConfig === 'function' && !p.setConfig.__watched) {
    var set = p.setConfig;
    p.setConfig = function () {
      var config = arguments[0];
      if (config && typeof config === 'object') {
        __configs.set(this, config);
        __built.add(config);
        // card-mod hands every editor a copy of the card's config.
        if (__editing && config.type === __editing.type) __built.add(__editing);
      }
      try { return set.apply(this, arguments); } catch (e) { __thrown.push(e); throw e; }
    };
    p.setConfig.__watched = true;
  }
  if (typeof c.getConfigElement === 'function' && !c.getConfigElement.__watched) {
    var get = c.getConfigElement;
    c.getConfigElement = function () {
      var out;
      try { out = get.apply(this, arguments); } catch (e) { __thrown.push(e); throw e; }
      if (out && typeof out.then === 'function') out.then(null, function (e) { __thrown.push(e); });
      return out;
    };
    c.getConfigElement.__watched = true;
  }
  // The card API's other editor: an object whose assertConfig takes the config.
  if (typeof c.getConfigEditor === 'function' && !c.getConfigEditor.__watched) {
    var editorOf = c.getConfigEditor;
    c.getConfigEditor = function () {
      return Promise.resolve(editorOf.apply(this, arguments)).then(function (editor) {
        var check = editor && editor.assertConfig;
        if (typeof check !== 'function' || check.__watched) return editor;
        editor.assertConfig = function () {
          var config = arguments[0];
          if (config && typeof config === 'object') __built.add(config);
          try { return check.apply(this, arguments); } catch (e) { __thrown.push(e); throw e; }
        };
        editor.assertConfig.__watched = true;
        return editor;
      }, function (e) { __thrown.push(e); throw e; });
    };
    c.getConfigEditor.__watched = true;
  }
}
// The app answers an element that asks for one of hass's fields by context,
// when no element around it did: the card editor reads its localize so.
function __answerContexts() {
  var proto = Object.getPrototypeOf(document.createElement('div'));
  while (!Object.prototype.hasOwnProperty.call(proto, 'dispatchEvent')) proto = Object.getPrototypeOf(proto);
  var dispatch = proto.dispatchEvent;
  proto.dispatchEvent = function (event) {
    if (!event || event.type !== 'context-request' || !__hass) return dispatch.call(this, event);
    var answered = false, callback = event.callback;
    event.callback = function () { answered = true; return callback.apply(this, arguments); };
    var result = dispatch.call(this, event), name = String(event.context);
    // A context is one of hass's fields, or a group of them (hassApi, ...).
    if (!answered && name in __hass) callback(__hass[name], function () {});
    else if (!answered && name.indexOf('hass') === 0) callback(__hass, function () {});
    return result;
  };
}
// What the frontend needs of a browser and the shared DOM does not have.
function __asBrowser() {
  globalThis.location = Object.assign(new URL('http://localhost/'),
    { assign: function () {}, replace: function () {}, reload: function () {} });
  // Elements take the ids of their parts from it; nothing here is a secret.
  if (!globalThis.crypto) globalThis.crypto = {
    getRandomValues: function (array) {
      for (var i = 0; i < array.length; i++) array[i] = Math.floor(Math.random() * 4294967296);
      return array;
    },
    randomUUID: function () {
      return 'xxxxxxxx-xxxx-4xxx-8xxx-xxxxxxxxxxxx'.replace(/x/g, function () {
        return Math.floor(Math.random() * 16).toString(16); });
    },
  };
  // Elements end their listeners and requests with one.
  if (!globalThis.AbortController) globalThis.AbortController = function () {
    var listeners = [];
    var signal = this.signal = { aborted: false, reason: undefined,
      addEventListener: function (type, run) { listeners.push(run); },
      removeEventListener: function (type, run) {
        listeners = listeners.filter(function (kept) { return kept !== run; }); },
      throwIfAborted: function () { if (signal.aborted) throw signal.reason; } };
    this.abort = function (reason) {
      if (signal.aborted) return;
      signal.aborted = true; signal.reason = reason;
      listeners.slice().forEach(function (run) { run({ type: 'abort', target: signal }); });
    };
  };
  // Form elements report through it; there is no form here.
  HTMLElement.prototype.attachInternals = function () {
    var valid = function () { return true; };
    return { states: new Set(), form: null, labels: [], willValidate: true, validity: { valid: true },
      validationMessage: '', setFormValue: function () {}, setValidity: function () {},
      checkValidity: valid, reportValidity: valid, shadowRoot: this.shadowRoot };
  };
  // A browser reads '<?' as a comment, and Lit marks a template's children with
  // it; linkedom drops it.
  (function () {
    var proto = Object.getPrototypeOf(document.createElement('template')), found;
    while (proto && !(found = Object.getOwnPropertyDescriptor(proto, 'innerHTML'))) proto = Object.getPrototypeOf(proto);
    Object.defineProperty(proto, 'innerHTML', { configurable: true, enumerable: found.enumerable, get: found.get,
      set: function (html) { found.set.call(this, String(html).replace(/<(\?[^>]*)>/g, '<!--$1-->')); } });
  })();
  // Lit moves one walker from template to template; linkedom's keeps its place.
  document.createTreeWalker = function (root, show) {
    var mask = show === undefined ? 0xFFFFFFFF : show;
    return { root: root, whatToShow: mask, currentNode: root, nextNode: function () {
      var node = this.currentNode;
      for (;;) {
        var next = node.firstChild;
        while (!next) {
          if (node === this.root) return null;
          next = node.nextSibling;
          if (!next) { node = node.parentNode; if (!node) return null; }
        }
        node = next;
        if ((mask >>> (node.nodeType - 1)) & 1) return (this.currentNode = node);
      }
    } };
  };
}
function __computeLocalize(module, language, strings) {
  // The module's one export that answers with a promise.
  var exported = req(String(module));
  var found = Object.keys(exported).map(function (k) { return exported[k]; }).filter(function (f) {
    try {
      var answer = typeof f === 'function' && f(document.createElement('div'), 'en', { en: {} });
      return !!answer && typeof answer.then === 'function';
    } catch (e) { return false; }
  });
  if (found.length !== 1) throw new Error(found.length + ' localize functions in the frontend');
  return found[0](document.createElement('div'), language, { [language]: strings });
}
function __errorCard(el, thrown, defined) {
  var config = __configs.get(el);
  return { message: config ? String(config.message) : '',
    exception: thrown ? String(thrown.name) : null, defined: defined };
}
function page(op, p) {
  try {
    if (op === 'eval') { (0, eval)(p); return {}; }
    if (op === 'boot') {
      __bootDom();
      __asBrowser();
      __answerContexts();
      // Modules import some bindings only under the app's runtime id.
      req.j = p;
      var define = customElements.define;
      customElements.define = function (n, c, o) { __watch(c); return define(n, c, o); };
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
    if (op === 'track') return { value: __track() };
    if (op === 'module') return { value: __modules[p] };
    if (op === 'ran') return { value: Object.keys(__runs) };
    if (op === 'wanted') return { value: __wanted.shift() };
    if (op === 'arrived') { __arrived(p.file, new TypeError(p.error)); return {}; }
    if (op === 'call') return { value: globalThis[p.name](p.argument) };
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
      __computeLocalize(p.localize, 'en', JSON.parse(__static(p.strings))).then(
        function (localize) { __hass = { localize: localize, language: 'en', locale: { language: 'en' },
          states: {} }; });
      return {};
    }
    if (op === 'headings') {
      return { value: { warning: __hass.localize('ui.errors.config.visual_editor_not_supported'),
        error: __hass.localize('ui.errors.config.configuration_error') } };
    }
    if (op === 'dashboard') {
      __timers = [];
      var c = p.config;
      __root.lovelace = { config: c, rawConfig: c, editMode: false, mode: 'storage' };
      // An editor reads the states of its config's entities (weather-forecast).
      __hass.states = p.states;
      return {};
    }
    if (op === 'preload') {
      p.forEach(function (t) {
        try { __classOf(t).then(null, function () {}); } catch (e) {}
        var editor = document.createElement('hui-card-element-editor');
        editor.hass = __hass;
        __preloaded[t] = { type: t };
        editor.value = __preloaded[t];
      });
      return {};
    }
    if (op === 'probe') {
      return { value: !!__preloaded[p] && __built.has(__preloaded[p]) };
    }
    if (op === 'check') {
      // Timers run only while the page loads. One a card set since then holds
      // that card and its editor in memory for as long as it is queued.
      __timers = [];
      __errors = [];
      if (__editor) __editor.remove();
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
      __thrown = [];
      if (__editor) __editor.remove();
      __editor = document.createElement('hui-card-element-editor');
      __editor.hass = __hass;
      // As the edit dialog passes it: the dashboard's config.
      __editor.lovelace = __root.lovelace.config;
      __editing = p;
      __editor.value = p;
      // On the page, so that it shows its warnings and errors.
      document.body.appendChild(__editor);
      return {};
    }
    if (op === 'edited') {
      // The editor lists its errors and its warnings under one alert each. It
      // has built the card's own editor once that was handed the config, and
      // leaves its visual mode when there is none or the config does not fit.
      var e = __editor, loaded = !!e && __built.has(__editing);
      var pending = { value: { pending: true, loaded: false } };
      if (!e || !e.shadowRoot || (!loaded && e.GUImode)) return pending;
      var listed = function (type) {
        var texts = [];
        e.shadowRoot.querySelectorAll('ha-alert').forEach(function (alert) {
          if (alert.getAttribute('alert-type') !== type) return;
          alert.querySelectorAll('li').forEach(function (item) { texts.push(String(item.textContent)); });
        });
        return texts;
      };
      var warnings = listed('warning'), errors = listed('error');
      // Not shown yet.
      if ((e.hasWarning && !warnings.length) || (e.hasError && !errors.length)) return pending;
      var shown = warnings.concat(errors);
      var cause = __thrown.filter(function (t) {
        return t && shown.indexOf(String(t.message)) >= 0; })[0];
      // Read: off the page again, which the next card is created on.
      e.remove();
      return { value: { loaded: loaded, warnings: warnings, errors: errors,
        exception: cause && cause.name ? [String(cause.name), String(cause.message)] : null } };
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
    # The name and message of the error behind them, when the editor's
    # setConfig or getConfigElement threw one.
    exception: tuple[str, str] | None = None


@dataclass(frozen=True)
class CardCheck:
    """The page's answer for one card.

    ``unchecked``: the time budget ran out before it. ``no_room``: the page was
    full before it. ``unanswered``: the page's call for it failed (now or for
    an earlier card of its type).
    """

    state: Literal["checked", "unchecked", "no_room", "unanswered"]
    error: ErrorCard | None = None
    editor: EditorAnswer | None = None
    # Why the card's visual editor was not checked, when it was not.
    editor_unchecked: str | None = None


class CardToCheck(NamedTuple):
    """A card position: ``type_only`` for a custom card's child, which that
    card fills in before the frontend sees it, so only its type is looked up."""

    config: dict[str, Any]
    type_only: bool = False
    # How many of the positions right behind it stand in this card.
    inside: int = 0


def _error_card(value: dict[str, Any] | None) -> ErrorCard | None:
    if value is None:
        return None
    return ErrorCard(str(value["message"]), value["exception"], value["defined"])


class FrontendPage(JsRuntime):
    """A page of the installed frontend that its own modules load into."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__("page", _PAGE_JS)
        self.build = build
        self._static = build._dir.parent / "static"

    def _start(self, dom: str, sources: dict[str, str], memory: int) -> dict[str, str]:
        """Boot the page with the frontend's ``Intl``; the module of each source
        file in ``sources``, by its key there."""
        self._context_call("set_memory_limit", memory)
        self._context_call("add_callable", "__chunk", self.build._chunk_source)
        self._context_call("add_callable", "__static", self._static_file)
        modules = self._found({"intl": _INTL, **sources})
        for step, payload in (
            ("eval", dom),
            ("boot", self.build._runtime_id),
            ("require", modules["intl"]),
        ):
            self._run(step, payload)
        self._settle_page()
        return modules

    def _found(self, wanted: dict[str, str]) -> dict[str, str]:
        """The build's module of each source file in ``wanted``, by its key."""
        found = {k: self.build.module_at(s) for k, s in wanted.items()}
        modules = {k: v for k, v in found.items() if v is not None}
        if missing := sorted(wanted[k] for k in found.keys() - modules.keys()):
            raise ValueError(f"the frontend build has no {', '.join(missing)} module")
        return modules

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

    def _settle_page(self, seconds: float = _SETTLE_SECONDS) -> None:
        self._settle(seconds, _SETTLE_JOBS, _SETTLE_TIMER_ROUNDS)


class _MemoryWatch:
    """Tells before each card of a save whether the page holds ``PAGE_MEMORY``.

    Measuring walks the page's whole memory, so one measurement serves several
    cards: twice as many as the last one, up to ``_MOST_CARDS``, and no more than
    would take half of what is left if each took as much as any earlier group of
    cards took together. What the cards of one group take beyond that is what
    ``SPARE_MEMORY`` is for."""

    _MOST_CARDS = 8

    def __init__(self, allocated: Callable[[], int]) -> None:
        self._allocated = allocated
        self._used = allocated()
        # From the start enough that a group of cards of 16 MB each stays within
        # what is left; the largest popular one tried took 12.
        self._most = SPARE_MEMORY / 2
        self._full = self._used >= PAGE_MEMORY
        # The first card goes by the measurement above, the second gets its own.
        self._cards, self._ahead = 1, 2

    def full(self) -> bool:
        self._ahead -= 1
        if self._full or self._ahead > 0:
            return self._full
        used = self._allocated()
        self._most = max(self._most, used - self._used)
        self._used, self._full = used, used >= PAGE_MEMORY
        safe = int((PAGE_MEMORY - used) / 2 / self._most)
        self._cards = max(1, min(2 * self._cards, self._MOST_CARDS, safe))
        self._ahead = self._cards
        return self._full

    def measure_next(self) -> None:
        """Measure before the next card: this one loads a file."""
        self._ahead = 1

    def before(self, cards: int) -> int | None:
        """What the page holds before the ``cards`` that stand in a stack, for
        ``room_again``; ``None`` when they and the stack fit at 16 MB a card."""
        most = 2 * cards * SPARE_MEMORY
        if not cards or self._used + self._most + most <= PAGE_MEMORY:
            return None
        return self._allocated()

    def room_again(self, before: int | None) -> bool:
        """Whether the page has room for what it took since ``before``: a stack
        makes all its cards again, in one call."""
        return before is None or 2 * self._allocated() - before <= PAGE_MEMORY


def _stacks_last(
    cards: Sequence[CardToCheck],
    memory: _MemoryWatch,
    check: Callable[[dict[str, Any], bool], CardCheck],
) -> list[CardCheck]:
    """The answer for each of ``cards``. Those that a card creates are checked
    before it, which shows whether the page has room for it. A custom card goes
    before those in it, whose elements it may define."""
    results = [CardCheck("no_room")] * len(cards)

    def check_at(index: int) -> int:
        """Returns the index behind the card and those in it."""
        card, type_only, inside = cards[index]
        first, end = index + 1, index + 1 + inside
        created = sum(not c.type_only for c in cards[first:end])
        if not created:
            results[index] = check(card, type_only)
        before = memory.before(created)
        following = first
        while following < end:
            following = check_at(following)
        full = any(result.state == "no_room" for result in results[first:end])
        if created and not full and memory.room_again(before):
            results[index] = check(card, type_only)
        return end

    following = 0
    while following < len(cards):
        following = check_at(following)
    return results


class CardPage(CardFileRuntime, FrontendPage):
    """The frontend's card modules and a dashboard's resource files in one page."""

    def __init__(
        self,
        build: FrontendBuild,
        dom: str,
        resources: list[tuple[Path, bool]],
        types: frozenset[str],
    ) -> None:
        """``types``: the built-in card types to load before any resource runs."""
        super().__init__(build)
        self.skipped: dict[Path, str] = {}
        self.types = types | {_PROBE_TYPE}
        self._memory: _MemoryWatch | None = None
        self._files = CardFiles(MAX_SOURCE_BYTES)
        self.files = self._files.read
        self.files.update((path, mtime(path)) for path, _ in resources)
        # Configs a card or its editor did not answer for: not run again.
        self._hung: set[str] = set()
        # For an editor, with the states it last hung on: it reads them.
        self._editor_hung: dict[str, str] = {}
        self._loading_until: float | None = None
        # Each module resource's evaluation record (``JsRuntime._module``).
        self._evaluated: dict[Path, int] = {}
        try:
            self.headings: EditorHeadings = self._prepare(dom, resources)
        except BaseException:
            self.close()
            raise

    def _prepare(self, dom: str, resources: list[tuple[Path, bool]]) -> EditorHeadings:
        modules = self._start(dom, _SOURCES, PAGE_MEMORY + SPARE_MEMORY)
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
        self._settle_page(_PRELOAD_SECONDS)
        if not self._run("probe", _PROBE_TYPE):
            raise ValueError("the frontend's card editor did not load")
        self._context_call("set_time_limit", CALL_SECONDS)
        self._loading_until = time.monotonic() + RESOURCES_SECONDS
        try:
            for path, module in resources:
                self._load(path, module)
        finally:
            self._loading_until = None
            self._context_call("set_time_limit", CALL_SECONDS)
        # Once every resource ran: a module may wait for another's elements.
        self._read_module_outcomes()
        return headings

    def _read_module_outcomes(self) -> bool:
        """Name the modules still pending or rejected; whether one that was
        pending finished. Read again after each check: a module may wait for
        what a card's ``setConfig`` does."""
        finished = False
        for path, number in self._evaluated.items():
            if self.skipped.get(path, _UNFINISHED) != _UNFINISHED:
                continue
            state, error = self._module_outcome(number)
            finished |= state != "pending" and self.skipped.get(path) == _UNFINISHED
            if state == "fulfilled":
                self.skipped.pop(path, None)
            elif state == "pending":
                self.skipped[path] = _UNFINISHED
            else:
                self.skipped[path] = "resource could not run in the dashboard page"
                _LOGGER.debug("Dashboard resource %s failed: %s", path, error)
        return finished

    def _has_room(self, size: int) -> bool:
        return self.allocated + size <= PAGE_MEMORY

    def _allow_loading(self) -> None:
        if self._loading_until is None:
            self._context_call("set_time_limit", CALL_SECONDS)
        if self._memory is not None:
            self._memory.measure_next()

    @property
    def reusable(self) -> bool:
        """Whether the page has room left for another save."""
        return self.allocated <= _REUSABLE_MEMORY

    def _load(self, path: Path, module: bool) -> None:
        try:
            self._limit_loading()
        except TimeoutError:
            self.skipped[path] = _OUT_OF_TIME
            return
        try:
            source = self._files.source(path, module, self._files_ran())
            if not self._has_room(compiled_size(source.encode())):
                self.skipped[path] = _NO_ROOM
                return
            if module:
                self._evaluated[path] = self._module(source)
            else:
                self._run("eval", source)
            self._settle_page()
        except SourceTooLarge:
            self.skipped[path] = "source size limit"
        except Exception:
            out_of_time = (
                self._loading_until is not None
                and time.monotonic() >= self._loading_until
            )
            self.skipped[path] = (
                _OUT_OF_TIME
                if out_of_time
                else "resource could not run in the dashboard page"
            )
            _LOGGER.debug("Dashboard resource %s did not load", path, exc_info=True)

    def check(
        self,
        config: dict[str, Any],
        cards: Sequence[CardToCheck],
        seconds: float,
        clock: Callable[[], float] = time.monotonic,
        states: dict[str, Any] | None = None,
    ) -> list[CardCheck]:
        """What the frontend shows for each card of the dashboard ``config``:
        the error card ``createCardElement`` puts in its place (``None`` when
        the card is created) and its visual editor's warnings and errors
        (``None`` when no editor loads). A ``type_only`` card is only looked up
        (``getCardElementClass``, or for a ``custom:`` type its element).

        A card is ``unchecked`` once ``seconds`` have passed by ``clock``,
        ``no_room`` once the page is full, and ``unanswered`` when the page's
        call for it failed: in this save, for an earlier card of its type; in
        an earlier save, for the same config on a dashboard with the same
        settings.

        ``states``: Home Assistant's state objects, by entity id, that the
        frontend's ``hass.states`` holds for the card editors."""
        self._run("dashboard", {"config": config, "states": states or {}})
        deadline = clock() + seconds
        memory = self._memory = _MemoryWatch(lambda: self.allocated)
        # A card or editor reads the dashboard's own settings (button-card's
        # templates), and an editor the states: one that hung is run again
        # once they change.
        settings = {k: v for k, v in config.items() if k != "views"}
        context = json.dumps(settings, sort_keys=True, default=str)
        seen = (context, json.dumps(states or {}, sort_keys=True))
        unresponsive: set[str] = set()
        editorless: set[str] = set()

        def check_card(card: dict[str, Any], type_only: bool) -> CardCheck:
            if clock() >= deadline:
                return CardCheck("unchecked")
            if memory.full():
                return CardCheck("no_room")
            return self._check_card(card, type_only, seen, unresponsive, editorless)

        results = _stacks_last(cards, memory, check_card)
        # A module that finished during the save may have defined a card found
        # undefined before it: the frontend creates it again then. That card
        # may let another module finish, so this repeats until none does.
        while self._read_module_outcomes():
            for index, (card, type_only, _) in enumerate(cards):
                error = results[index].error
                if error is not None and error.defined is False:
                    results[index] = check_card(card, type_only)
        return results

    def _check_card(
        self,
        card: dict[str, Any],
        type_only: bool,
        seen: tuple[str, str],
        unresponsive: set[str],
        editorless: set[str],
    ) -> CardCheck:
        """``seen``: the dashboard's settings and the states (``check``), for
        the configs that did not answer."""
        card_type = str(card.get("type"))
        asked = json.dumps([type_only, card], sort_keys=True, default=str)
        key = asked + seen[0]
        if card_type in unresponsive or key in self._hung:
            return CardCheck("unanswered")
        try:
            error = self._look_up(card_type) if type_only else self._create(card)
        except Exception:
            _LOGGER.debug("Card %s did not answer", card_type, exc_info=True)
            unresponsive.add(card_type)
            self._hung.add(key)
            return CardCheck("unanswered")
        editor, unchecked = (
            (None, None)
            if type_only
            else self._edit(card, (key, seen[1]), editorless, error is not None)
        )
        return CardCheck("checked", error, editor, unchecked)

    def _create(self, card: dict[str, Any]) -> ErrorCard | None:
        return _error_card(self._run("check", card))

    def _look_up(self, card_type: str) -> ErrorCard | None:
        self._run("type", card_type)
        self._run_jobs(CALL_SECONDS)
        typed = self._run("typed", None)
        if typed is None:
            raise TimeoutError(f"the frontend did not look up card type {card_type}")
        return _error_card(typed["error"])

    def _edit(
        self,
        card: dict[str, Any],
        asked: tuple[str, str],
        editorless: set[str],
        failed: bool,
    ) -> tuple[EditorAnswer | None, str | None]:
        """The visual editor's answer, within a shorter limit, or why it was
        not checked. An editor that does not answer in time is not asked again
        for its type in this save (``editorless``), or for this config while
        the states are the ones it last hung on (``asked``: the config's key
        and the states); the card's own verdict stands. When the card
        ``failed`` (an error card), an editor that never built its element
        (one for a type the frontend lacks) adds nothing to that verdict."""
        card_type = str(card.get("type"))
        key, states = asked
        if card_type in editorless or self._editor_hung.get(key) == states:
            return None, _DID_NOT_ANSWER
        self._context_call("set_time_limit", EDITOR_SECONDS)
        try:
            self._run("edit", card)
            self._run_jobs(EDITOR_SECONDS)
            edited = self._run("edited", None)
        except Exception:
            _LOGGER.debug("Card editor %s did not answer", card_type, exc_info=True)
            editorless.add(card_type)
            self._editor_hung[key] = states
            return None, _DID_NOT_ANSWER
        finally:
            self._context_call("set_time_limit", CALL_SECONDS)
        self._editor_hung.pop(key, None)
        if failed and not edited["loaded"]:
            return None, None
        if edited.get("pending"):
            # Its editor is still loading: no verdict on the config.
            return None, _DID_NOT_ANSWER
        if not edited["loaded"] and edited["errors"]:
            # What the frontend's editor shows when it could not build the
            # card's editor: a fact about the editor, not the config.
            return None, f"it did not load ({'; '.join(map(str, edited['errors']))})"
        exception = edited["exception"]
        return EditorAnswer(
            [str(w) for w in edited["warnings"]],
            [str(e) for e in edited["errors"]],
            (str(exception[0]), str(exception[1])) if exception else None,
        ), None

    def _run_jobs(self, seconds: float) -> None:
        """Run the page's queued promises, not its timers (cards' own), for up to
        ``seconds``, or ``CALL_SECONDS`` when a card asks for a file."""
        started = time.monotonic()
        deadline = started + seconds
        jobs = 0
        while jobs < _SETTLE_JOBS and time.monotonic() < deadline:
            if self._context_call("execute_pending_job"):
                jobs += 1
            elif self._load_wanted():
                deadline = started + CALL_SECONDS
            else:
                return

    def _limit_loading(self) -> None:
        """While resources load, each call runs within the time they have left."""
        if self._loading_until is None:
            return
        remaining = self._loading_until - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("the dashboard page's resources ran out of time")
        self._context_call("set_time_limit", min(CALL_SECONDS, remaining))

    def _settle_step(self) -> None:
        self._limit_loading()
