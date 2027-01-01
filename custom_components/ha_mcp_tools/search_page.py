"""The frontend page ``ha_search`` filters entities on, and its group rule.

The installed frontend's Settings > Entities page is shown on the page host
(``page_host``) and used as a user does: its filters are set and its table is
read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .frontend_build import unreadable
from .page_host import HostedPage, PageReader, remaining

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
    """The Entities page's filters and the frontend's rule for a group's
    members."""

    def __init__(self, page: HostedPage) -> None:
        super().__init__(page, _ENTITIES, GROUP_SOURCE, script=_SEARCH_JS)
        self._group = GROUP_SOURCE
        self._members_rule = False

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
