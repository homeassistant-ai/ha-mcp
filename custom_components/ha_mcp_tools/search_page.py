"""The frontend page ``ha_search`` runs Home Assistant's own searches on.

It creates the frontend's quick bar and its Settings > Entities page and calls
their search and filter with what Core sends a browser.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from . import page_scripts
from .card_page import LOCALIZE, FrontendPage
from .error_wording import stopped_at_time_limit

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

_LOGGER = logging.getLogger(__name__)

# A find over 16,000 entities needs more than the dashboard page's 128 MB.
_MEMORY = 256 * 1024 * 1024
_SOURCES = {
    "localize": LOCALIZE,
    "quick bar": "src/dialogs/quick-bar/ha-quick-bar.ts",
    "entities page": "src/panels/config/entities/ha-config-entities.ts",
}
_SEARCH_JS = r"""
var __localize = null;
function __setLocalize(p) {
  __localize = null;
  __computeLocalize(p.module, p.language, p.titles).then(
    function (localize) { __localize = localize; });
}
function __find(p) {
  if (!__localize) throw new Error('the localize function did not load');
  var bar = document.createElement('ha-quick-bar');
  var hass = Object.assign({ localize: __localize, locale: { language: p.data.language } }, p.data);
  bar.hass = hass;
  return bar._filterGroup('entity', bar._getEntitiesMemoized(hass), p.query).map(
    function (item) { return item.stateObj.entity_id; });
}
function __statuses() {
  return document.createElement('ha-config-entities')._states(function (key) { return key; }).map(
    function (status) { return status.value; });
}
function __filter(p) {
  // The page passes over a filter it does not know.
  var code = String(customElements.get('ha-config-entities'));
  Object.keys(p.filters).forEach(function (key) {
    if (code.indexOf('"' + key + '"') < 0) throw new Error('the Entities page has no ' + key);
  });
  var page = document.createElement('ha-config-entities');
  var key = function (k) { return k; };
  page.hasUpdated = true;  // a first update reads the browser's stored filters
  page.hass = { states: p.states, localize: key, formatEntityName: key };
  page._entities = p.entities;
  page._entitySources = p.sources;
  page._exposedEntities = p.exposed;
  // Lists the entities outside the registry.
  page.willUpdate(new Map([['_entities', undefined], ['_entitySources', undefined]]));
  return page._filteredEntitiesAndDomains(key, page._entities, {}, {},
    page._entitiesWithoutUniqueId, p.filters, {}, page._exposedEntities, p.entries, [])
    .filteredEntities.map(function (entity) { return entity.entity_id; });
}
"""


class SearchPage(FrontendPage):
    """The quick bar's entity search and the Entities page's filters."""

    def __init__(self, build: FrontendBuild, dom: str) -> None:
        super().__init__(build)
        self._localized: tuple[str, dict[str, str]] | None = None
        try:
            modules = self._start(dom, _SOURCES, _MEMORY)
            self._localize_module = modules["localize"]
            self._run("eval", _SEARCH_JS)
            for name in ("quick bar", "entities page"):
                self._run("require", modules[name])
            self._settle_page()
            # The choices of the page's status filter.
            self.statuses: list[str] = self._call("__statuses", None)
        except BaseException:
            self.close()
            raise

    def _call(self, name: str, argument: Any) -> Any:
        return self._run("call", {"name": name, "argument": argument})

    def _call_until(self, deadline: float, name: str, argument: Any) -> Any:
        """Stop the call at ``deadline`` (``time.monotonic``). QuickJS counts the
        process's CPU time, so a busy host can move the stop either way."""
        import quickjs  # installed at runtime

        self._context_call("set_time_limit", _remaining(deadline))
        try:
            return self._call(name, argument)
        except quickjs.JSException as err:
            if stopped_at_time_limit(err):
                raise TimeoutError from err
            raise
        finally:
            # Off again: under a limit QuickJS refuses the calls that read files.
            self._context_call("set_time_limit", -1)

    def find(
        self, data: dict[str, Any], titles: dict[str, str], query: str, deadline: float
    ) -> list[str]:
        """The entities the quick bar finds in ``data`` (its ``hass``), best
        first; ``titles`` are Core's ``title`` translations."""
        localized = (data["language"], titles)
        if self._localized != localized:
            self._call(
                "__setLocalize",
                {
                    "module": self._localize_module,
                    "language": data["language"],
                    "titles": titles,
                },
            )
            self._settle_page()
            self._localized = localized
        found: list[str] = self._call_until(
            deadline, "__find", {"data": data, "query": query}
        )
        return found

    def filter(self, data: dict[str, Any], deadline: float) -> list[str]:
        """The entities the Entities page keeps."""
        kept: list[str] = self._call_until(deadline, "__filter", data)
        return kept


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


class FrontendSearch:
    """The search page of one frontend build, made for the first search."""

    def __init__(self, build: FrontendBuild) -> None:
        self._build = build
        self._page: SearchPage | None = None
        self._lock = threading.Lock()

    def use[T](self, deadline: float, run: Callable[[SearchPage], T]) -> T:
        """``run`` with the page, waiting for its turn until ``deadline``. A page
        that failed is not used again; one whose search was stopped is."""
        if not self._lock.acquire(timeout=_remaining(deadline)):
            raise TimeoutError
        try:
            if self._page is None:
                try:
                    self._page = SearchPage(self._build, page_scripts.read_bundled())
                except Exception:
                    # A search that has already been answered cannot say it.
                    _LOGGER.warning("The search page did not load", exc_info=True)
                    raise
            try:
                return run(self._page)
            except TimeoutError:
                raise
            except Exception:
                page, self._page = self._page, None
                page.close()
                raise
        finally:
            self._lock.release()
