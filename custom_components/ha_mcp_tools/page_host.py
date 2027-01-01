"""A page of the installed frontend, shown as a browser shows it.

A tool that needs what a Home Assistant page makes of Core's data creates that
page's own element here and reads what the page hands its own elements, by their
public properties. The page gets the frontend's ``hass`` as a property and, from
frontend 20261223 on, as Lit contexts, and what it asks Core is answered by Core:
each command goes through a connection of Core's WebSocket API, run as the user
who called. Nothing here reads the frontend's code or a private member, so a new
frontend with the same pages needs no change.
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import queue
import threading
import time
from collections.abc import Callable, Collection
from typing import TYPE_CHECKING, Any, cast

from homeassistant.components.websocket_api.connection import ActiveConnection
from homeassistant.components.websocket_api.const import ERR_TIMEOUT
from homeassistant.components.websocket_api.http import WebSocketAdapter
from homeassistant.helpers.json import json_dumps
from homeassistant.util.json import json_loads

from . import page_scripts
from .card_page import _SETTLE_SECONDS, LOCALIZE, PAGE_MEMORY, FrontendPage
from .error_wording import stopped_at_time_limit
from .runtime_holders import RuntimeHolder

if TYPE_CHECKING:
    from homeassistant.auth.models import User
    from homeassistant.core import Context, HomeAssistant

    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

# How long one command of a page may take.
ANSWER_SECONDS = 10.0

# What the frontend makes hass's formatters of.
_FORMATTERS = {
    "state": "src/common/entity/compute_state_display.ts",
    "attribute": "src/common/entity/compute_attribute_display.ts",
    "name": "src/common/entity/compute_entity_name_display.ts",
}

_HOST_JS = r"""
var __hassOfPage = null, __app = null, __page = null, __refused = [], __localize = null;
// The service calls and other commands a page would send, recorded instead, and
// the dialogs it opens.
var __called = [], __unsent = [], __recording = false, __shown = 0, __dialogs = [], __dialog = null, __subscribed = 0;
var __formatters = null;
// The page's own, which a reader may stand in for while its page is shown.
var __setTimeout = globalThis.setTimeout;
// The lists a page takes by context that Core did not give: it shows nothing of them.
var __listsRefused = [];
// A shown page asks Core what it asks, as in a browser. Once the caller acts on
// it (__acting), and for a caller that sends nothing, its requests are kept.
// A page goes on without an answer Core refused, so each refusal is counted.
// A page that is no longer the one shown sends nothing.
function __ask(message, shown) {
  if (shown !== __shown) return Promise.reject({ code: 'not_sent' });
  var reply = __recording ? null : JSON.parse(__core(JSON.stringify(message)));
  if (reply === null) { __unsent.push(message); return Promise.reject({ code: 'not_sent' }); }
  if (!reply.error) return Promise.resolve(reply);
  __refused.push(message.type + ': ' + reply.error.message);
  return Promise.reject(reply.error);
}
function __acting() { __unsent = []; __recording = true; }
function __callWS(message, shown) {
  return __ask(message, shown).then(function (reply) { return reply.result; });
}
var __noop = function () {};
function __connection(shown) {
  return {
    connected: true, options: {}, addEventListener: __noop, removeEventListener: __noop,
    sendMessage: __noop,
    sendMessagePromise: function (message) { return __callWS(message, shown); },
    subscribeEvents: function () {
      __subscribed += 1;
      return Promise.resolve(function () { __subscribed -= 1; });
    },
    subscribeMessage: function (callback, message) {
      return __ask(message, shown).then(function (reply) {
        reply.events.forEach(function (event) { callback(event); });
        return __noop;
      });
    },
  };
}
// The lists a page takes as a context of their own, which the app reads from Core.
var __lists = { extendedEntities: 'config/entity_registry/list',
  labels: 'config/label_registry/list', configEntries: 'config_entries/get' };
function __context(name) {
  if (name in __hassOfPage) return __hassOfPage[name];
  if (name === 'entityStatesHub') return {
    ready: true, states: new Map(Object.entries(__hassOfPage.states)),
    get: function (id) { return __hassOfPage.states[id]; },
    subscribe: function () { return __noop; },
    subscribeEntities: function () { return __noop; } };
  // Groups of hass's own fields: hassApi, hassRegistries, hassFormatters, ...
  return name.indexOf('hass') === 0 ? __hassOfPage : undefined;
}
(function () {
  var proto = Object.getPrototypeOf(document.createElement('div'));
  while (!Object.prototype.hasOwnProperty.call(proto, 'dispatchEvent')) proto = Object.getPrototypeOf(proto);
  var dispatch = proto.dispatchEvent;
  proto.dispatchEvent = function (event) {
    if (!event || event.type !== 'context-request') return dispatch.call(this, event);
    var name = String(event.context), value = __context(name);
    // At once: a page reads what it asked for as soon as it is connected.
    if (value !== undefined) event.callback(value, __noop);
    else if (name in __lists) __callWS({ type: __lists[name] }, __shown).then(
      function (list) { event.callback(list, __noop); },
      function (error) { if (!error || error.code !== 'not_sent') __listsRefused.push(__lists[name]); });
    // Any other context is one an element of the page provides.
    else return dispatch.call(this, event);
    return true;
  };
})();
var __localizeError = '';
function __setLocalize(p) {
  __localize = null; __localizeError = '';
  __computeLocalize(p.module, p.language, p.strings).then(
    function (localize) { __localize = localize; },
    function (error) { __localizeError = ': ' + String(error && error.message || error); });
}
// hass's own formatters, from the functions the app makes them of.
function __loadFormatters(modules) {
  var state = req(String(modules.state)), attribute = req(String(modules.attribute));
  var names = req(String(modules.name));
  // This one has no name in a build: it is the one that names a sample so.
  var sample = { entities: { 'a.b': { entity_id: 'a.b', device_id: 'd', name: 'Entity', labels: [] } },
    devices: { d: { id: 'd', name: 'Device', labels: [] } }, areas: {}, floors: {} };
  var named = Object.keys(names).map(function (key) { return names[key]; }).filter(function (compute) {
    try {
      return compute({ entity_id: 'a.b', state: '', attributes: {} },
        [{ type: 'device' }, { type: 'entity' }], sample) === 'Device Entity';
    } catch (e) { return false; }
  });
  if (named.length !== 1 || !state.computeStateDisplay || !attribute.computeAttributeValueDisplay)
    throw new Error('the frontend formats entities another way');
  __formatters = function (h) {
    return {
      formatEntityState: function (entity, value) {
        return state.computeStateDisplay(h.localize, entity, h.locale, h.config, h.entities, value); },
      formatEntityAttributeName: function (entity, name) {
        return attribute.computeAttributeNameDisplay(h.localize, entity, h.entities, name); },
      formatEntityAttributeValue: function (entity, name, value) {
        return attribute.computeAttributeValueDisplay(h.localize, entity, h.locale, h.config, h.entities, name, value); },
      formatEntityName: function (entity, name, options) { return named[0](entity, name, h, options); },
    };
  };
}
// The hass of the page shown as ``shown``, over the caller's fields of it.
function __hassFor(p, shown) {
  if (!__localize) throw new Error('the localize function did not load' + __localizeError);
  var localize = __localize;
  // The frontend keeps some answers for the callWS they came from.
  var callWS = function (message) { return __callWS(message, shown); };
  var hass = Object.assign({
    connection: __connection(shown), connected: true, callWS: callWS, sendWS: __noop,
    callApi: function (method, path) { return Promise.reject(new Error(method + ' ' + path)); },
    callService: function (domain, service, data) {
      __called.push({ domain: domain, service: service, data: data });
      return Promise.resolve();
    },
    localize: localize, language: p.language, selectedLanguage: null,
    locale: { language: p.language, number_format: 'language', time_format: 'language',
      date_format: 'language', first_weekday: 'language', time_zone: 'local' },
    translationMetadata: { fragments: [], translations: {} }, resources: {},
    loadBackendTranslation: function () { return Promise.resolve(localize); },
    loadFragmentTranslation: function () { return Promise.resolve(localize); },
    auth: { data: { hassUrl: '' } },
    themes: { darkMode: false, themes: {}, default_theme: 'default' }, selectedTheme: null,
    panels: {}, panelUrl: '', userData: {}, services: {}, dockedSidebar: 'docked',
    states: {}, entities: {}, devices: {}, areas: {}, floors: {}, narrowViewport: false,
    reducedMotion: true, hassUrl: function (path) { return path; } }, p.hass);
  return Object.assign(hass, __formatters(hass));
}
// The page shown is left, as when another one is opened: what it still asks
// is not sent.
function __leave() {
  if (__app) __app.remove();
  __app = null; ++__shown; __refused = []; __listsRefused = [];
  globalThis.setTimeout = __setTimeout;
}
function __show(p) {
  __leave();
  __called = []; __unsent = []; __recording = false; __dialogs = []; __dialog = null; __subscribed = 0;
  __hassOfPage = __hassFor(p, ++__shown);
  __app = document.createElement('home-assistant');
  __app.hass = __hassOfPage;
  document.body.appendChild(__app);
  __page = document.createElement(p.tag);
  __page.hass = __hassOfPage;
  Object.assign(__page, p.properties);
  __page.addEventListener('show-dialog', function (event) { __dialogs.push(event.detail); });
  __app.attachShadow({ mode: 'open' }).appendChild(__page);
}
// Every element ``tag`` a page shows, in its order, also inside other elements.
function __all(root, tag) {
  return (root ? Array.from(root.querySelectorAll('*')) : []).reduce(function (found, element) {
    return found.concat(element.localName === tag ? [element] : [], __all(element.shadowRoot, tag));
  }, []);
}
function __within(root, tag) { return __all(root, tag)[0] || null; }
// Show the dialog the page opened last, as the frontend's dialog manager does.
function __openDialog() {
  var opened = __dialogs[__dialogs.length - 1];
  if (!opened) return false;
  Promise.resolve(opened.dialogImport && opened.dialogImport()).then(function () {
    __dialog = document.createElement(opened.dialogTag);
    __dialog.hass = __hassOfPage;
    __app.shadowRoot.appendChild(__dialog);
    return __dialog.showDialog(opened.dialogParams);
  }).catch(function (error) { __refused.push(String(error)); });
  return true;
}
// For a page that is a dialog itself.
function __showAsDialog(params) { __dialog = __page; __page.showDialog(params); }
function __words(element) { return element.textContent.replace(/\s+/g, ' ').trim(); }
// What the open dialog says; null when none is shown.
function __dialogTexts() {
  var frame = __dialog && __within(__dialog.shadowRoot, 'ha-dialog');
  if (!frame) return null;
  return { title: frame.getAttribute('header-title') || '',
    text: __all(__dialog.shadowRoot, 'p').map(__words).filter(Boolean).join(' ') };
}
function __click(element) { element.dispatchEvent(new Event('click')); }
function __handed(p) {
  var element = __within(__page.shadowRoot, p.tag);
  if (!element) return null;
  var value = element[p.property];
  if (value === undefined || value === null) return { missing: true };
  if (p.field) value = value.map(function (row) { return row[p.field]; });
  return { value: JSON.parse(JSON.stringify(value)) };
}
function __refusals() { return __refused; }
function __listRefusals() { return __listsRefused; }
// An export the build renamed: the one export of ``module`` that passes
// ``test``, which calls it or reads it.
function __export(module, test) {
  var exported = req(String(module)), found = [];
  Object.keys(exported).forEach(function (key) {
    try { if (test(exported[key])) found.push(exported[key]); } catch (e) { /* not this one */ }
  });
  if (found.length !== 1) throw new Error('the frontend exports it another way (' + found.length + ' matches)');
  return found[0];
}
"""


class CoreAnswers:
    """Core's answers to the commands a page sends, as ``user``. The page keeps
    count of those Core refuses (``__refusals``); ``unanswered`` names those
    Core was too slow for. ``unasked`` are commands Core is not sent: what the
    caller reads does not need their answer."""

    def __init__(
        self, hass: HomeAssistant, user: User, unasked: Collection[str] = ()
    ) -> None:
        self._hass = hass
        self._unasked = unasked
        self.unanswered: list[str] = []
        # Set on Core's loop, read on the page's thread, which may outlast it.
        self._closed = False
        # What Core sent, read on the page's thread: a registry can be megabytes.
        self._sent: queue.SimpleQueue[bytes | str | dict[str, Any]] = (
            queue.SimpleQueue()
        )
        self._last = 0
        # Core keeps the connection a task runs for in a context variable.
        self._context = contextvars.copy_context()
        self._connection = self._context.run(
            ActiveConnection,
            WebSocketAdapter(_LOGGER, {"connid": id(self)}),
            hass,
            self._sent.put,
            user,
            None,
            None,
        )

    def __call__(self, sent: str) -> str:
        """Answer one command; runs on the page's thread, which waits for it."""
        if self._closed:
            return "null"  # the caller has answered: kept, like a page left
        message = json_loads(sent)
        assert isinstance(message, dict)
        if message["type"] in self._unasked:
            return nothing_asked(sent)
        try:
            return self._ask(message)
        except TimeoutError:
            self.unanswered.append(str(message["type"]))
            return json.dumps({"error": {"code": ERR_TIMEOUT, "message": ERR_TIMEOUT}})

    def _ask(self, message: dict[str, Any]) -> str:
        self._last += 1
        message["id"] = self._last
        self._hass.loop.call_soon_threadsafe(
            self._context.run, self._connection.async_handle, message
        )
        until = time.monotonic() + ANSWER_SECONDS
        # A subscription may send what there is before its result, or right after.
        events = []
        while (reply := self._read(until))["type"] != "result":
            events.append(reply.get("event"))
        if not reply["success"]:
            return json_dumps({"error": reply["error"]})
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0), self._hass.loop).result(
            ANSWER_SECONDS
        )
        # What is queued now, without waiting: an earlier subscription's event
        # may be all there is.
        while True:
            try:
                queued = self._message(self._sent.get_nowait())
            except queue.Empty:
                break
            if queued["id"] == self._last:
                events.append(queued.get("event"))
        return json_dumps({"result": reply["result"], "events": events})

    @staticmethod
    def _message(sent: bytes | str | dict[str, Any]) -> dict[str, Any]:
        message: Any = sent if isinstance(sent, dict) else json_loads(sent)
        return message  # type: ignore[no-any-return]

    def _read(self, until: float) -> dict[str, Any]:
        """The next message to the last command."""
        while True:
            try:
                sent = self._sent.get(timeout=max(0.0, until - time.monotonic()))
            except queue.Empty as err:
                raise TimeoutError from err
            message = self._message(sent)
            if message["id"] == self._last:
                return message

    def close(self) -> None:
        """End what the page subscribed to, and send Core nothing more of it;
        runs on Core's loop."""
        self._closed = True
        self._context.run(self._connection.async_handle_close)


def nothing_asked(sent: str) -> str:
    """For a page whose requests to Core are not needed for what is read: they
    are kept, not sent."""
    return "null"


async def core_answers(
    hass: HomeAssistant, context: Context, unasked: Collection[str] = ()
) -> CoreAnswers:
    """Core's answers for the user of ``context``, who sent the command."""
    user = await hass.auth.async_get_user(context.user_id or "")
    assert user is not None  # Core ran the command for this user
    return CoreAnswers(hass, user, unasked)


async def core_command(
    hass: HomeAssistant, context: Context, message: dict[str, Any]
) -> Any:
    """Core's result for one WebSocket command, sent as the user of ``context``
    without a page; its refusal raises with the command and Core's message."""
    from homeassistant.exceptions import HomeAssistantError

    answers = await core_answers(hass, context)
    try:
        sent = await hass.async_add_executor_job(answers, json_dumps(message))
    finally:
        answers.close()
    reply = cast("dict[str, Any]", json_loads(sent))
    if "error" in reply:
        raise HomeAssistantError(f"{message['type']}: {reply['error']['message']}")
    return reply["result"]


class HostedPage(FrontendPage):
    """Pages of the frontend, by their source files; one is shown at a time."""

    def __init__(self, build: FrontendBuild, *sources: str) -> None:
        super().__init__(build)
        self._answer: Callable[[str], str] = nothing_asked
        self._localized: tuple[str, dict[str, str]] | None = None
        try:
            # With the caller's: an error names every file the build lacks.
            wanted = {"localize": LOCALIZE, **_FORMATTERS, **{s: s for s in sources}}
            modules = self._start(page_scripts.read_bundled(), wanted, PAGE_MEMORY)
            self._localize_module = modules["localize"]
            self._modules: dict[str, str] = {}
            self._context_call("add_callable", "__core", self._ask)
            self.load(_HOST_JS)
            self.call("__loadFormatters", {kind: modules[kind] for kind in _FORMATTERS})
            self.add(*sources)
        except BaseException:
            self.close()
            raise

    def add(self, *sources: str) -> None:
        """Load the build's modules of more of the frontend's source files."""
        for source, module in self._found({s: s for s in sources}).items():
            self._run("require", module)
            self._modules[source] = module
        self.settle()

    def leave(self) -> None:
        """Leave what the page shows; until it shows something else, Core is
        asked nothing."""
        self.call("__leave")
        self._answer = nothing_asked

    def _ask(self, sent: str) -> str:
        return self._answer(sent)

    def call(self, name: str, argument: Any = None) -> Any:
        return self._run("call", {"name": name, "argument": argument})

    def call_until(self, deadline: float, name: str, argument: Any) -> Any:
        """Stop the call at ``deadline`` (``time.monotonic``). QuickJS counts the
        process's CPU time, so a busy host can move the stop either way."""
        import quickjs  # installed at runtime

        self._context_call("set_time_limit", remaining(deadline))
        try:
            return self.call(name, argument)
        except quickjs.JSException as err:
            if stopped_at_time_limit(err):
                raise TimeoutError from err
            raise
        finally:
            # Off again: under a limit QuickJS refuses the calls that ask Core.
            self._context_call("set_time_limit", -1)

    def load(self, script: str) -> None:
        """Run ``script``, which defines what reads the page."""
        self._run("eval", script)

    def module(self, source: str) -> str:
        """The build's module of the page's source file ``source``."""
        return self._modules[source]

    def settle(self, seconds: float = _SETTLE_SECONDS) -> None:
        """Let the page finish what it started; a page Core did not answer in
        time fails: it shows less than it would, and nothing says so."""
        self._settle_page(seconds)

    def _settle_page(self, seconds: float = _SETTLE_SECONDS) -> None:
        super()._settle_page(seconds)
        if unanswered := getattr(self._answer, "unanswered", None):
            raise TimeoutError(", ".join(unanswered))

    def show(
        self,
        tag: str,
        hass: dict[str, Any],
        answer: Callable[[str], str],
        strings: dict[str, str] | None = None,
        **properties: Any,
    ) -> None:
        """Show the page's element ``tag`` with ``hass`` and ``properties``.
        ``answer`` is asked what the page asks Core; ``strings`` are the
        translations it finds."""
        # Left before this caller's ``answer`` is the page's: getting the texts
        # lets the page run, and with it what the one before still had to ask.
        self.leave()
        self._shown = tag
        self._answer = answer
        self.localize(hass["language"], strings)
        self.call(
            "__show",
            {
                "tag": tag,
                "hass": hass,
                "language": hass["language"],
                "properties": properties,
            },
        )
        self.settle()

    def localize(self, language: str, strings: dict[str, str] | None = None) -> None:
        """Have the page's texts in ``language``, over ``strings``."""
        localized = (language, strings or {})
        if self._localized == localized:
            return
        self._localized = None  # one that fails is loaded again
        self.call(
            "__setLocalize",
            {
                "module": self._localize_module,
                "language": language,
                "strings": localized[1],
            },
        )
        self.settle()
        self._localized = localized

    def handed(self, tag: str, name: str, field: str | None = None) -> Any:
        """What the page hands its element ``tag`` as ``name``, or only the
        ``field`` of each of its rows. A page that shows no such element, hands
        it no such thing, or was refused a list it shows is not read."""
        found = self.call("__handed", {"tag": tag, "property": name, "field": field})
        why = "; ".join(self.call("__refusals"))
        if found is None or "missing" in found:
            lacks = f"shows no {tag}" if found is None else f"hands {tag} no {name}"
            raise ValueError(f"{self._shown} {lacks}{why and f' ({why})'}")
        if self.call("__listRefusals"):
            raise ValueError(f"{self._shown} was refused: {why}")
        return found["value"]


def remaining(deadline: float) -> float:
    """The seconds left until ``deadline`` (``time.monotonic``)."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


class PageReader:
    """What one feature reads on the page all of them share (``SharedPage``).
    The names its ``script`` defines are its own among the readers'."""

    def __init__(self, page: HostedPage, *sources: str, script: str = "") -> None:
        self.page = page
        page.add(*sources)
        page.load(script)


class SharedPage(RuntimeHolder):
    """The one page of a frontend build that every reader uses, made when it is
    used and kept for the next use, whichever reader's. Almost all of its memory
    is what any page of the frontend needs."""

    def __init__(self, build: FrontendBuild) -> None:
        self._build = build
        self._page: HostedPage | None = None
        self._readers: dict[Callable[[HostedPage], PageReader], PageReader] = {}
        super().__init__()

    def use[R: PageReader, T](
        self,
        reader: Callable[[HostedPage], R],
        deadline: float,
        run: Callable[[R], T],
    ) -> T:
        """``run`` with ``reader``'s part of the page, waiting for its turn until
        ``deadline``. A page whose run raised is closed and made again next
        time; one whose run timed out is kept. A run that fails on a page
        earlier runs used gets a new page once: it may have lacked the memory
        they left taken."""
        with self._using(remaining(deadline)):
            used = self._page is not None
            try:
                return self._run(reader, run)
            except TimeoutError:
                raise
            except Exception:
                if not used:
                    raise
            remaining(deadline)
            return self._run(reader, run)

    def _run[R: PageReader, T](
        self, reader: Callable[[HostedPage], R], run: Callable[[R], T]
    ) -> T:
        try:
            page = self._page = self._page or HostedPage(self._build)
            # What another reader left is not this one's.
            page.leave()
            if reader not in self._readers:
                self._readers[reader] = reader(page)
        except Exception:
            # The caller may have timed out and answered already.
            _LOGGER.warning("A frontend page did not load", exc_info=True)
            self._close_runtimes()
            raise
        try:
            result = run(cast("R", self._readers[reader]))
        except TimeoutError:
            raise
        except Exception:
            self._close_runtimes()
            raise
        # The next reader may need as much again.
        if page.allocated > PAGE_MEMORY // 2:
            self._close_runtimes()
        return result

    def _close_runtimes(self) -> None:
        page, self._page = self._page, None
        self._readers = {}
        if page is not None:
            page.close()


_SHARED = threading.Lock()


def shared_page(build: FrontendBuild) -> SharedPage:
    """The page the readers of ``build`` share."""
    with _SHARED:
        if build.shared_page is None:
            build.shared_page = SharedPage(build)
        shared: SharedPage = build.shared_page
        return shared
