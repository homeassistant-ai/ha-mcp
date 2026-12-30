"""Custom (``custom:``) cards, asked about themselves (issue #2632).

A custom card ships as a JavaScript file registered as a dashboard resource
(``/local/...`` from ``www``, where the Marketplace puts cards under
``/local/community/``, and ``/hacsfiles/...``, the path Home Assistant keeps
serving ``www/community`` on for YAML resources). For ``describe``, each
file runs in its own QuickJS sandbox on top of core-js, for the browser APIs
QuickJS lacks, and linkedom, a DOM written for non-browser runtimes: no
network, and of the filesystem only what the file imports from its own folder
(``card_files``). The card lists itself in
``window.customCards`` and its editor's form lists its fields. A saved
dashboard's cards are checked on one page that also holds the frontend's own
card creation (``card_page``).

core-js and linkedom ship in the component's bundle (``page_scripts``). A
checkout whose bundle was not built lacks them, and then cards are not checked.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from . import page_scripts
from .card_files import (
    FILES_JS,
    CardFileRuntime,
    CardFiles,
    SourceTooLarge,
    unchanged,
)
from .card_runtime import SPARE_MEMORY, compiled_size
from .runtime_holders import RuntimeHolder

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .card_page import CardCheck, CardPage, CardToCheck, EditorHeadings
    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

# A card file is the user's own installed frontend code, but it still runs in
# Home Assistant's process: each describe sandbox and the whole set of them are
# capped (the dashboard page has its own cap, see ``card_page``), and a card
# that spins (endless promises or timers) is cut off rather than awaited.
# advanced-camera-card 8.3.0, the largest popular card tried, holds 38 MB.
BUNDLE_MEMORY = 50 * 1024 * 1024
TOTAL_MEMORY = 4 * BUNDLE_MEMORY
MAX_SOURCE_BYTES = 8 * 1024 * 1024
_CALL_SECONDS = 5
# Editor enrichment must leave time for later cards in a dashboard save.
_EDITOR_SECONDS = 0.5
_PREPARE_SECONDS = 15.0
_REFRESH_SECONDS = 10.0
_SETTLE_JOBS = 20_000
_SETTLE_SECONDS = 5.0
_RESOURCE_PREFIXES = (("/hacsfiles/", "www/community"), ("/local/", "www"))

# The browser globals a card file or the frontend reads at load, over linkedom.
DOM_JS = (
    FILES_JS
    + r"""
// Keeps the outcome of the module last set as ``__module``; its number.
var __modules = [];
function __track() {
  var r = { state: 'pending', error: null };
  __module.then(function () { r.state = 'fulfilled'; },
    function (e) { r.state = 'rejected'; r.error = String(e); });
  __module = undefined;
  return __modules.push(r) - 1;
}
function __bootDom() {
  var dom = __linkedom.parseHTML('<!doctype html><html><head></head><body></body></html>');
  var g = globalThis;
  // Every DOM class linkedom exports, so `instanceof` checks have a target;
  // the window's own (document-bound) class wins where it has one.
  Object.keys(__linkedom).forEach(function (n) {
    if (/^[A-Z]/.test(n)) g[n] = dom[n] !== undefined ? dom[n] : __linkedom[n];
  });
  g.document = dom.document;
  g.window = g; g.self = g; g.parent = g; g.top = g;
  var registry = g.__registry = {};
  var define = dom.customElements.define.bind(dom.customElements);
  g.customElements = {
    define: function (n, c, o) { registry[n] = c; try { define(n, c, o); } catch (e) {} },
    get: function (n) { return registry[n]; },
    // linkedom's own: it settles only once the element is defined. The
    // frontend rebuilds a card when it settles, so settling for an element
    // that is never defined would rebuild it without end.
    whenDefined: function (n) { return dom.customElements.whenDefined(n); },
    upgrade: function () {},
  };
  var noop = function () {};
  g.__timers = [];
  g.setTimeout = function (f) { if (typeof f === 'function') g.__timers.push(f); return g.__timers.length; };
  g.requestAnimationFrame = g.setTimeout;
  g.clearTimeout = g.clearInterval = g.cancelAnimationFrame = noop;
  g.setInterval = function () { return 0; };
  g.queueMicrotask = function (f) { Promise.resolve().then(f); };
  g.addEventListener = g.removeEventListener = noop;
  g.dispatchEvent = function () { return true; };
  var observer = function () { return { observe: noop, unobserve: noop, disconnect: noop }; };
  g.ResizeObserver = g.IntersectionObserver = observer;
  if (!g.MutationObserver) g.MutationObserver = observer;
  if (!g.CSSStyleSheet) { g.CSSStyleSheet = function () {}; g.CSSStyleSheet.prototype.replaceSync = noop;
    g.CSSStyleSheet.prototype.replace = function () { return Promise.resolve(this); }; }
  g.navigator = { userAgent: 'quickjs', language: 'en', languages: ['en'], maxTouchPoints: 0 };
  g.location = { href: 'http://localhost/', pathname: '/', search: '', hash: '', origin: 'http://localhost' };
  g.history = { pushState: noop, replaceState: noop };
  g.localStorage = g.sessionStorage = { getItem: function () { return null; }, setItem: noop, removeItem: noop };
  g.matchMedia = function () { return { matches: false, addListener: noop, removeListener: noop,
    addEventListener: noop, removeEventListener: noop }; };
  g.getComputedStyle = function () { return { getPropertyValue: function () { return ''; } }; };
  g.fetch = function () { return Promise.reject(new Error('no network')); };
  g.screen = { width: 1280, height: 800 }; g.devicePixelRatio = 1; g.innerWidth = 1280; g.innerHeight = 800;
  g.performance = { now: function () { return Date.now(); }, mark: noop, measure: noop };
  g.CSS = { supports: function () { return false; }, escape: function (s) { return s; } };
  g.getSelection = function () { return null; }; g.scrollTo = noop;
  if (!g.console) g.console = {};
  ['log', 'info', 'warn', 'error', 'debug', 'trace', 'table', 'dir', 'dirxml', 'group',
    'groupCollapsed', 'groupEnd', 'time', 'timeEnd', 'timeLog', 'count', 'countReset', 'assert',
    'clear'].forEach(function (m) { if (!g.console[m]) g.console[m] = noop; });
}
"""
)

_RUNTIME_JS = (
    DOM_JS
    + r"""
var __pending = {};
var __hass = { localize: function (k) { return k; }, states: {}, entities: {}, devices: {}, areas: {},
  config: { components: [], version: '', unit_system: {} }, locale: { language: 'en' }, language: 'en',
  themes: { darkMode: false, themes: {} }, user: { is_admin: true }, services: {},
  connection: { subscribeMessage: function () { return Promise.resolve(function () {}); } },
  callWS: function () { return Promise.resolve({}); }, formatEntityState: function () { return ''; } };
function __plain(v) {
  return JSON.parse(JSON.stringify(v, function (k, x) { return typeof x === 'function' ? undefined : x; }));
}
function __formOf(value) {
  var found = null;
  (function walk(v, depth) {
    if (found || !v || depth > 8) return;
    if (Array.isArray(v)) {
      if (v.length && v.every(function (x) { return x && typeof x === 'object' && 'name' in x &&
          ('selector' in x || 'schema' in x || 'type' in x); })) { found = v; return; }
      v.forEach(function (x) { walk(x, depth + 1); });
    } else if (typeof v === 'object' && v.values) { walk(v.values, depth + 1); }
  })(value, 0);
  return found ? __plain(found) : null;
}
function card(op, p) {
  try {
    if (op === 'eval') { (0, eval)(p); return {}; }
    if (op === 'boot') { __bootDom(); return {}; }
    if (op === 'track') return { value: __track() };
    if (op === 'module') return { value: __modules[p] };
    if (op === 'ran') return { value: Object.keys(__runs) };
    if (op === 'wanted') return { value: __wanted.shift() };
    if (op === 'arrived') { __arrived(p.file, new TypeError(p.error)); return {}; }
    if (op === 'pump') { var fs = __timers; __timers = []; fs.forEach(function (f) { try { f(); } catch (e) {} });
      return { value: fs.length }; }
    if (op === 'cards') { return { value: { tags: Object.keys(__registry), cards: (window.customCards || [])
      .map(function (c) { return { type: c.type, name: c.name, description: c.description }; }) } }; }
    var C = __registry[p.tag];
    if (!C) return { error: 'not registered' };
    if (op === 'prepare') {
      var slot = __pending[p.tag] = {};
      var pending = false;
      function store(key, value) {
        if (value && typeof value.then === 'function') {
          pending = true;
          Promise.resolve(value).then(function (v) { slot[key] = v; }, function () {});
        } else { slot[key] = value; }
      }
      if (C.getConfigForm) store('form', C.getConfigForm());
      if (C.getConfigElement) store('editor', C.getConfigElement());
      return { value: pending };
    }
    var slot2 = __pending[p.tag] || {};
    if (op === 'form') {
      if (slot2.form && slot2.form.schema) return { value: __plain(slot2.form.schema) };
      var ed = slot2.editor;
      if (!ed || !ed.render) return { value: null };
      ed.hass = __hass;
      try { ed.setConfig(p.config); } catch (e) {}
      return { value: __formOf(ed.render()) };
    }
    return { error: 'unknown op' };
  } catch (e) {
    return { error: String(e) };
  }
}
"""
)


def resource_path(config_dir: Path, url: str) -> Path | None:
    """The file a dashboard resource URL serves, kept inside its www folder."""
    path = unquote(url.split("?", 1)[0].split("#", 1)[0])
    for prefix, folder in _RESOURCE_PREFIXES:
        if path.startswith(prefix):
            base = (config_dir / folder).resolve()
            target = (base / path[len(prefix) :]).resolve()
            if target.is_relative_to(base) and target.suffix == ".js":
                return target
    return None


class CardBundle(CardFileRuntime):
    """One resource file running in its own sandbox."""

    def __init__(
        self,
        dom: str,
        path: Path,
        files: CardFiles,
        *,
        module: bool = False,
        deadline: float | None = None,
    ) -> None:
        source = files.source(path, module)
        self._files = files
        # Until when an editor may load files; the card itself gets no more time.
        self._load_deadline = 0.0
        super().__init__("card", _RUNTIME_JS)
        self._prepare_deadline = min(
            time.monotonic() + _PREPARE_SECONDS,
            deadline if deadline is not None else float("inf"),
        )
        try:
            self._prepare(dom, source, module)
        except BaseException:
            self.close()
            raise

    def _prepare(self, dom: str, source: str, module: bool) -> None:
        self._context_call("set_memory_limit", BUNDLE_MEMORY + SPARE_MEMORY)
        self._context_call("set_time_limit", _CALL_SECONDS)
        for step, payload in (("eval", dom), ("boot", None)):
            self._limit_preparation()
            error = self._js(step, payload).get("error")
            if error:
                raise ValueError(error)
        needed = self.allocated + compiled_size(source.encode())
        if needed > BUNDLE_MEMORY + SPARE_MEMORY:
            raise MemoryError("no room to compile the file")
        self._limit_preparation()
        number = None
        if module:
            number = self._module(source)
        elif error := self._js("eval", source).get("error"):
            raise ValueError(error)
        # What the file queued when it ran.
        self._settle(_SETTLE_SECONDS, _SETTLE_JOBS)
        self._limit_preparation()
        if self.allocated > BUNDLE_MEMORY:
            raise MemoryError("the file takes too much memory")
        listed = self._js("cards", None)["value"]
        # A module that failed, or never finished, before defining any card
        # did not load.
        if number is not None and not listed["tags"]:
            state, error = self._module_outcome(number)
            if state != "fulfilled":
                raise ValueError(error or "the module did not finish loading")
        self.tags: list[str] = listed["tags"]
        self.cards: list[dict[str, Any]] = listed["cards"]
        self._context_call("set_time_limit", _CALL_SECONDS)
        self._prepared: set[str] = set()
        self._editor_unavailable: set[str] = set()

    def _has_room(self, size: int) -> bool:
        return self.allocated + size <= BUNDLE_MEMORY

    def _allow_loading(self) -> None:
        self._prepare_deadline = max(self._prepare_deadline, self._load_deadline)
        self._limit_preparation()

    def _prepare_tag(self, tag: str) -> None:
        """Load one editor without consuming the dashboard's whole check budget."""
        if tag in self._prepared:
            return
        self._prepare_deadline = time.monotonic() + _EDITOR_SECONDS
        self._load_deadline = time.monotonic() + _CALL_SECONDS
        try:
            self._limit_preparation()
            answer = self._js("prepare", {"tag": tag})
            if error := answer.get("error"):
                raise ValueError(error)
            if answer.get("value"):
                self._settle(_SETTLE_SECONDS, _SETTLE_JOBS)
        finally:
            self._context_call("set_time_limit", _CALL_SECONDS)
        self._prepared.add(tag)

    def _editor_ready(self, tag: str) -> bool:
        if tag in self._editor_unavailable:
            return False
        try:
            self._prepare_tag(tag)
            return True
        except Exception:
            _LOGGER.debug("Custom card editor %s did not load", tag, exc_info=True)
            self._editor_unavailable.add(tag)
            return False

    def _limit_preparation(self) -> None:
        remaining = self._prepare_deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Custom card preparation exceeded its budget")
        self._context_call("set_time_limit", min(_CALL_SECONDS, remaining))

    def _settle_step(self) -> None:
        self._limit_preparation()

    def form(self, tag: str) -> list[Any] | None:
        if not self._editor_ready(tag):
            return None
        try:
            value = self._js("form", {"tag": tag, "config": {"type": f"custom:{tag}"}})
        except Exception:  # noqa: BLE001
            self._editor_unavailable.add(tag)
            return None
        form = value.get("value")
        return form if isinstance(form, list) else None


@dataclass(frozen=True)
class PageCheck:
    """A dashboard's cards as checked on the dashboard page."""

    cards: list[CardCheck]
    # Resources that did not run on the page (or cannot run there), with why:
    # a custom card they would define is not called missing.
    not_loaded: dict[str, str]
    headings: EditorHeadings


class CustomCards(RuntimeHolder):
    """The dashboard resources: each in its own sandbox, which describes the
    custom cards it registers by element tag, and all of them on the dashboard
    page (``card_page``), which checks a saved dashboard's cards."""

    def __init__(self, dom: str) -> None:
        self._dom = dom
        # Each resource's sandbox, with the modification time of every file it
        # was made from or looked for.
        self._bundles: dict[
            Path, tuple[dict[Path, float | None], CardBundle | None]
        ] = {}
        self._modules: set[Path] = set()
        self._extras: set[Path] = set()
        self._capacity_skipped: set[Path] = set()
        self._budget_deferred: set[Path] = set()
        self._refresh_deadline: float | None = None
        self._card_types: list[dict[str, Any]] = []
        self._skipped: dict[Path, str] = {}
        self._status: dict[str, Any] = {"state": "ready", "resources": []}
        self._files: list[Path] = []
        self._unsupported: list[dict[str, str]] = []
        self._page: CardPage | None = None
        self._page_key: tuple[Any, ...] | None = None
        super().__init__()

    def refresh(
        self,
        files: list[Path],
        modules: set[Path] | None = None,
        unsupported: list[dict[str, str]] | None = None,
        extras: set[Path] | None = None,
    ) -> None:
        """Load new or changed resource files; drop removed ones.

        ``unsupported``: the resources no file can be read for (``resource``,
        ``reason``). ``extras``: the files only the frontend's extra modules
        name; a dashboard resource takes a describe sandbox from them."""
        # Readers retain a runtime until their native call finishes. Replacement
        # must wait, then dispose it before its heap reservation can be reused.
        with self._using():
            self._refresh_deadline = time.monotonic() + _REFRESH_SECONDS
            self._files = list(files)
            self._extras = set(extras or ())
            self._unsupported = list(unsupported or [])
            try:
                self._refresh(files, modules)
            finally:
                self._card_types = [
                    {**card, "type": f"custom:{card['type']}"}
                    for _, bundle in self._bundles.values()
                    if bundle is not None
                    for card in bundle.cards
                    if isinstance(card.get("type"), str)
                ]
                self._refresh_deadline = None
                resources = [
                    *(
                        {"resource": str(p), "reason": reason}
                        for p, reason in self._skipped.items()
                    ),
                    *self._unsupported,
                ]
                self._status = {
                    "state": "partial" if resources else "ready",
                    "resources": resources,
                }

    def _drop(self, path: Path) -> None:
        removed = self._bundles.pop(path, None)
        if removed is not None and removed[1] is not None:
            removed[1].close()

    def _refresh(self, files: list[Path], modules: set[Path] | None) -> None:
        assert self._refresh_deadline is not None
        module_paths = modules or set()
        for changed in self._modules ^ module_paths:
            self._drop(changed)
        self._modules = set(module_paths)
        self._capacity_skipped.intersection_update(files)
        self._budget_deferred.intersection_update(files)
        self._skipped = {p: r for p, r in self._skipped.items() if p in files}
        for gone in set(self._bundles) - set(files):
            self._drop(gone)
        attempted = 0
        for path in sorted(files, key=lambda p: p not in self._budget_deferred):
            if time.monotonic() >= self._refresh_deadline:
                if path not in self._bundles:
                    self._skipped[path] = "refresh budget; awaiting a later request"
                continue
            try:
                stat = path.stat()
            except OSError:
                self._drop(path)
                self._capacity_skipped.discard(path)
                self._budget_deferred.discard(path)
                self._skipped[path] = "resource file is missing or unreadable"
                continue
            if (
                path in self._bundles
                and unchanged(self._bundles[path][0])
                and path not in self._capacity_skipped
            ):
                continue
            self._drop(path)
            self._budget_deferred.discard(path)
            card_files = CardFiles(MAX_SOURCE_BYTES)
            card_files.read[path] = stat.st_mtime
            self._bundles[path] = (
                card_files.read,
                self._load(path, stat.st_size, card_files),
            )
            if (
                attempted
                and self._bundles[path][1] is None
                and time.monotonic() >= self._refresh_deadline
            ):
                # A late bundle got only the remainder of this pass. Retry it
                # first next time; failure with a full budget stays cached.
                self._bundles.pop(path)
                self._budget_deferred.add(path)
                self._skipped[path] = "refresh budget; awaiting a later request"
            attempted += 1

    def _load(self, path: Path, size: int, files: CardFiles) -> CardBundle | None:
        self._capacity_skipped.discard(path)
        self._skipped.pop(path, None)
        # Reserve what each sandbox may hold once its file is loaded. Its limit
        # is ``SPARE_MEMORY`` higher, for what the card compiles later.
        reserved = sum(
            BUNDLE_MEMORY for _, b in self._bundles.values() if b is not None
        )
        if size > MAX_SOURCE_BYTES:
            self._skipped[path] = "source size limit"
            _LOGGER.debug("Custom card bundle %s skipped: source size cap", path)
            return None
        if reserved + BUNDLE_MEMORY > TOTAL_MEMORY and path not in self._extras:
            # The describe sandboxes are for the dashboard's own card files: a
            # dashboard resource takes the sandbox of an extra module.
            for extra in self._extras:
                if self._bundles.get(extra, (0.0, None))[1] is not None:
                    self._drop(extra)
                    self._capacity_skipped.add(extra)
                    self._skipped[extra] = "memory limit"
                    reserved -= BUNDLE_MEMORY
                    break
        if reserved + BUNDLE_MEMORY > TOTAL_MEMORY:
            self._capacity_skipped.add(path)
            self._skipped[path] = "memory limit"
            _LOGGER.debug("Custom card bundle %s skipped: memory cap", path)
            return None
        self._make_room()
        try:
            return CardBundle(
                self._dom,
                path,
                files,
                module=path in self._modules,
                deadline=self._refresh_deadline,
            )
        except (SourceTooLarge, MemoryError) as err:
            large = isinstance(err, SourceTooLarge)
            self._skipped[path] = "source size limit" if large else "memory limit"
            _LOGGER.debug("Custom card bundle %s skipped: %r", path, err)
            return None
        except Exception:
            self._skipped[path] = "bundle could not run in the inspection sandbox"
            _LOGGER.debug("Custom card bundle %s did not load", path, exc_info=True)
            return None

    def _owner(self, tag: str) -> tuple[Path, CardBundle] | None:
        for path, (_, bundle) in self._bundles.items():
            if bundle is not None and tag in bundle.tags:
                return path, bundle
        return None

    def check_cards(
        self,
        build: FrontendBuild,
        config: dict[str, Any],
        cards: list[CardToCheck],
        seconds: float,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        states: dict[str, Any] | None = None,
        hold_seconds: float | None = None,
    ) -> PageCheck:
        """Each card as the frontend creates and edits it on the dashboard page
        (``CardPage.check``, which ``states`` is for), with the resources that
        did not run there. ``hold_seconds``: how long the page and the sandboxes
        are kept afterwards (``_using``).

        A save stops waiting at ``deadline`` (by ``clock``): one whose turn at
        the page comes after it builds and checks nothing, so saves that gave
        up do not keep the page from the next one."""
        from .card_page import CardPage

        types = {
            t
            for c, _ in cards
            if isinstance(t := c.get("type"), str) and not t.startswith("custom:")
        }
        with self._using(hold_seconds=hold_seconds):
            if deadline is not None and clock() >= deadline:
                raise TimeoutError("the save stopped waiting for the dashboard page")
            key = tuple((p, p in self._modules) for p in self._files)
            same = (
                self._page is not None
                and self._page.build is build
                and self._page_key == key
                and unchanged(self._page.files)
            )
            if self._page is None or not same or not types <= self._page.types:
                # A page loads built-in card types before any resource runs:
                # one a dashboard newly uses needs a new page.
                if same and self._page is not None:
                    types |= self._page.types
                self._close_page()
                self._make_room()
                self._page = CardPage(
                    build,
                    self._dom,
                    [(p, p in self._modules) for p in self._files],
                    frozenset(types),
                )
                self._page_key = key
            try:
                results = self._page.check(config, cards, seconds, clock, states)
            except Exception:
                # A page too full to take the dashboard would fail every later
                # save; the next one makes a new page.
                self._close_page()
                raise
            not_loaded = {str(p): r for p, r in self._page.skipped.items()}
            not_loaded.update({r["resource"]: r["reason"] for r in self._unsupported})
            checked = PageCheck(results, not_loaded, self._page.headings)
            if not self._page.reusable:
                self._close_page()
            return checked

    def close(self) -> None:
        """Dispose every sandbox and the page."""
        with self._lock:
            self._close_runtimes()

    @property
    def keeps_runtimes(self) -> bool:
        # Read without the lock, so from a copy.
        bundles = list(self._bundles.values())
        return self._page is not None or any(bundle for _, bundle in bundles)

    def _close_runtimes(self) -> None:
        # A file that did not load holds no runtime; that it did not is kept, or
        # the next use would run it again.
        for path, (_, bundle) in list(self._bundles.items()):
            if bundle is not None:
                self._drop(path)
        self._close_page()

    def _close_page(self) -> None:
        if self._page is not None:
            self._page.close()
            self._page = None

    def card_types(self) -> list[dict[str, Any]]:
        # Called on HA's event loop: use published metadata without waiting for
        # the lock held by native work in an executor.
        return [dict(card) for card in self._card_types]

    def status(self) -> dict[str, Any]:
        """Published resource coverage; no wait on the native runtime lock."""
        return {
            "state": self._status["state"],
            "resources": [dict(r) for r in self._status["resources"]],
        }

    def describe(self, tag: str) -> dict[str, Any] | None:
        with self._using():
            owner = self._owner(tag)
            if owner is None:
                return None
            path, bundle = owner
            listed = next((c for c in bundle.cards if c.get("type") == tag), {})
            fields = bundle.form(tag)
            if bundle.allocated > BUNDLE_MEMORY:
                # What editors leave behind: the next use makes it again.
                self._drop(path)
            result = {
                "type": f"custom:{tag}",
                "name": listed.get("name"),
                "description": listed.get("description"),
                "fields": fields,
            }
            if fields is not None:
                result["field_coverage"] = "partial"
            return result


_custom: CustomCards | None = None
_REFRESH_LOCK = asyncio.Lock()
_refresh_task: asyncio.Task[CustomCards | None] | None = None
_resource_error: str | None = None


def reset_custom_cards_state() -> None:
    """Clear the process cache between isolated component lifecycles."""
    global _custom, _refresh_task, _resource_error
    if _custom is not None:
        _custom.close()
    _custom = None
    _refresh_task = None
    _resource_error = None


def custom_load_status(custom: CustomCards | None) -> dict[str, Any]:
    status = (
        custom.status()
        if custom is not None
        else {"state": "unavailable", "resources": []}
    )
    if _refresh_task is not None and not _refresh_task.done():
        status["state"] = "loading"
    elif _resource_error:
        status.update(state="unavailable", reason=_resource_error)
    return status


async def _async_dom(hass: HomeAssistant) -> str | None:
    """The bundled core-js and linkedom, read off the event loop; ``None``
    when the bundle lacks them."""
    try:
        dom: str = await hass.async_add_executor_job(page_scripts.read_bundled)
    except OSError:
        _LOGGER.debug("The component bundle lacks a page script", exc_info=True)
        return None
    return dom


async def _async_resource_files(
    hass: HomeAssistant,
) -> tuple[dict[Path, bool], list[dict[str, str]], set[Path]]:
    """The files of the frontend's extra modules (``extra_module_url``, which
    the browser loads first) and of the dashboard resources, with whether each
    is a module; the resources no file is read for; and which of the files
    only the extra modules name."""
    from homeassistant.components.frontend import DATA_EXTRA_MODULE_URL

    from .websocket_api.dashboards import _lovelace_container

    extra = hass.data.get(DATA_EXTRA_MODULE_URL)
    items: list[dict[str, Any]] = [
        {"type": "module", "url": url, "extra": True}
        for url in sorted(extra.urls if extra else [])
    ]
    resources = getattr(_lovelace_container(hass), "resources", None)
    if resources is not None:
        await resources.async_get_info()  # loads a storage collection on first use
        items.extend(resources.async_items() or [])
    found: tuple[dict[Path, bool], list[dict[str, str]], set[Path]]
    found = await hass.async_add_executor_job(
        _resource_files, Path(hass.config.config_dir), items
    )
    return found


def _resource_files(
    config_dir: Path, items: list[dict[str, Any]]
) -> tuple[dict[Path, bool], list[dict[str, str]], set[Path]]:
    """Resolve paths off the event loop, including symlink/filesystem checks."""
    files: dict[Path, bool] = {}
    unsupported: list[dict[str, str]] = []
    extras: set[Path] = set()
    for item in items:
        if item.get("type") in ("module", "js") and isinstance(item.get("url"), str):
            if (path := resource_path(config_dir, item["url"])) is not None:
                files.setdefault(path, item["type"] == "module")
                # A file the dashboard's resources name too is a resource.
                (extras.add if item.get("extra") else extras.discard)(path)
            else:
                unsupported.append(
                    {
                        "resource": item["url"],
                        "reason": "only local JavaScript resources can be inspected",
                    }
                )
    return files, unsupported, extras


async def async_get_custom_cards(
    hass: HomeAssistant, timeout: float | None = None
) -> CustomCards | None:
    """Current resources, retaining published metadata during a slow refresh.

    Callers share a refresh that outlives their timeout instead of queuing more.
    """
    global _refresh_task
    if _refresh_task is None or _refresh_task.done():
        _refresh_task = hass.async_create_background_task(
            async_refresh_custom_cards(hass), "ha_mcp_tools custom cards"
        )
    try:
        return await asyncio.wait_for(asyncio.shield(_refresh_task), timeout)
    except TimeoutError:
        return _custom


async def async_refresh_custom_cards(hass: HomeAssistant) -> CustomCards | None:
    global _custom, _resource_error
    async with _REFRESH_LOCK:
        try:
            files, unsupported, extras = await _async_resource_files(hass)
            _resource_error = None
            if _custom is None:
                dom = await _async_dom(hass)
                if dom is None:
                    _resource_error = (
                        "the component bundle lacks its page scripts "
                        "(bundle/core-js.js, bundle/linkedom.js)"
                    )
                    return _custom
                _custom = CustomCards(dom)
            await hass.async_add_executor_job(
                _custom.refresh,
                list(files),
                {path for path, module in files.items() if module},
                unsupported,
                extras,
            )
        except Exception:
            _resource_error = "dashboard resources could not be inspected"
            _LOGGER.debug("Custom cards are unavailable", exc_info=True)
        return _custom
