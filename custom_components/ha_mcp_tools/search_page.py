"""The frontend pages ``ha_search`` runs Home Assistant's own searches on.

The installed frontend's quick bar and its Settings > Entities page are shown on
the page host (``page_host``) and used as a user does: the quick bar's list is
asked for a text, and the Entities page's filters are set and its table is read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .frontend_build import unreadable
from .page_host import HostedPage, PageReader, remaining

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
function __filter(filters) {
  Object.keys(filters).forEach(function (tag) {
    var box = __within(__page.shadowRoot, tag);
    if (!box) throw new Error('the Entities page has no ' + tag);
    box.dispatchEvent(new CustomEvent('data-table-filter-changed',
      { detail: { value: filters[tag], items: undefined } }));
  });
}
"""


class SearchPage(PageReader):
    """The quick bar's entity search, the Entities page's filters and the
    frontend's rule for a group's members."""

    def __init__(self, page: HostedPage) -> None:
        super().__init__(page, _QUICK_BAR, _ENTITIES, GROUP_SOURCE, script=_SEARCH_JS)
        self._group = GROUP_SOURCE
        self._members_rule = False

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
        page = self.page
        remaining(deadline)
        page.show("ha-quick-bar", hass, answer, titles)
        page.call("__openQuickBar")
        page.settle(remaining(deadline))
        page.call("__quickBarOpened")
        page.settle(remaining(deadline))
        found: list[str] = page.call_until(deadline, "__find", query)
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
        page = self.page
        remaining(deadline)
        route = {"prefix": "/config/entities", "path": ""}
        page.show("ha-config-entities", hass, answer, route=route)
        statuses = [s["value"] for s in page.handed("ha-filter-states", "states")]
        page.call("__filter", filters)
        page.settle(remaining(deadline))
        remaining(deadline)  # a page stopped half way lists what it had before
        listed: list[str] = page.handed(
            "hass-tabs-subpage-data-table", "data", "entity_id"
        )
        return statuses, listed

    def members(self, items: list[Any], deadline: float) -> list[list[str] | None]:
        """The members the frontend reads for each ``[state, registry entry]``,
        None for one that is no group."""
        if not self._members_rule:
            try:
                self.page.call("__loadMembers", self.page.module(self._group))
            except ValueError as err:
                raise unreadable(self._group, err) from err
            self._members_rule = True
        found: list[list[str] | None] = self.page.call_until(
            deadline, "__members", items
        )
        return found
