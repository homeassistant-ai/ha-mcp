"""The frontend pages ``ha_search`` runs Home Assistant's own searches on.

The installed frontend's quick bar and its Settings > Entities page are shown on
one page host (``page_host``) and used as a user does: the quick bar's list is
asked for a text, and the Entities page's filters are set and its table is read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .error_wording import stopped_at_time_limit
from .frontend_build import unreadable
from .page_host import HostedPage, KeptPage, remaining

if TYPE_CHECKING:
    from .frontend_build import FrontendBuild

# A find over 16,000 entities needs more than ``card_page.PAGE_MEMORY``.
_MEMORY = 256 * 1024 * 1024
_QUICK_BAR = "src/dialogs/quick-bar/ha-quick-bar.ts"
_ENTITIES = "src/panels/config/entities/ha-config-entities.ts"
GROUP_SOURCE = "src/data/group.ts"
_SEARCH_JS = r"""
// The rule for a group's members: of what its module exports, the one that reads
// them from a registry entry before the state.
var __membersOf = null;
function __loadMembers(module) {
  __membersOf = __export(module, function (rule) {
    return String(rule({ attributes: { entity_id: ['a.b'] } },
      { capabilities: { group_entities: ['c.d'] } })) === 'c.d' && rule({ attributes: {} }) === undefined;
  });
}
function __members(items) {
  return items.map(function (item) {
    var ids = __membersOf(item[0], item[1]);
    return ids === undefined ? null : ids;
  });
}
function __openQuickBar() { __page.showDialog({ mode: 'entity' }); }
function __quickBarOpened() {
  var dialog = __within(__page.shadowRoot, 'ha-adaptive-dialog');
  if (!dialog) throw new Error('the quick bar shows no ha-adaptive-dialog');
  dialog.dispatchEvent(new Event('wa-after-show'));
}
function __find(query) {
  var picker = __within(__page.shadowRoot, 'ha-picker-combo-box');
  if (!picker) throw new Error('the quick bar shows no ha-picker-combo-box');
  return picker.getItems(query, 'entity').filter(function (item) { return item.stateObj; })
    .map(function (item) { return item.stateObj.entity_id; });
}
function __choose(filters) {
  Object.keys(filters).forEach(function (tag) {
    var box = __within(__page.shadowRoot, tag);
    if (!box) throw new Error('the Entities page has no ' + tag);
    box.dispatchEvent(new CustomEvent('data-table-filter-changed',
      { detail: { value: filters[tag], items: undefined } }));
  });
}
"""


class SearchPage(HostedPage):
    """The quick bar's entity search, the Entities page's filters and the
    frontend's rule for a group's members."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, _QUICK_BAR, _ENTITIES, GROUP_SOURCE, memory=_MEMORY)
        self._group = GROUP_SOURCE
        self._members_rule = False
        try:
            self.load(_SEARCH_JS)
        except BaseException:
            self.close()
            raise

    def _call_until(self, deadline: float, name: str, argument: Any) -> Any:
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

    def find(
        self,
        hass: dict[str, Any],
        titles: dict[str, str],
        answer: Callable[[str], str],
        query: str,
        deadline: float,
    ) -> list[str]:
        """The entities the quick bar finds in ``hass``, best first; ``titles``
        are Core's ``title`` translations."""
        remaining(deadline)
        self.show("ha-quick-bar", hass, answer, titles)
        self.call("__openQuickBar")
        self.settle(remaining(deadline))
        self.call("__quickBarOpened")
        self.settle(remaining(deadline))
        found: list[str] = self._call_until(deadline, "__find", query)
        return found

    def filter(
        self,
        hass: dict[str, Any],
        filters: dict[str, list[str]],
        answer: Callable[[str], str],
        deadline: float,
    ) -> tuple[list[str], list[str]]:
        """The choices of the Entities page's status filter, and the entities its
        table lists with ``filters``."""
        remaining(deadline)
        route = {"prefix": "/config/entities", "path": ""}
        self.show("ha-config-entities", hass, answer, route=route)
        statuses = [s["value"] for s in self.handed("ha-filter-states", "states")]
        self.call("__choose", filters)
        self.settle(remaining(deadline))
        remaining(deadline)  # a page stopped half way lists what it had before
        listed: list[str] = self.handed(
            "hass-tabs-subpage-data-table", "data", "entity_id"
        )
        return statuses, listed

    def members(self, items: list[Any], deadline: float) -> list[list[str] | None]:
        """The members the frontend reads for each ``[state, registry entry]``,
        None for one that is no group."""
        if not self._members_rule:
            try:
                self.call("__loadMembers", self.module(self._group))
            except ValueError as err:
                raise unreadable(self._group, err) from err
            self._members_rule = True
        found: list[list[str] | None] = self._call_until(deadline, "__members", items)
        return found


class FrontendSearch(KeptPage[SearchPage]):
    """The search page of one frontend build, made for the first search."""

    def __init__(self, build: FrontendBuild) -> None:
        super().__init__(build, SearchPage)
