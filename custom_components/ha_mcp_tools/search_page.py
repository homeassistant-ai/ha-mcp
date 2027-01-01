"""The frontend page ``ha_search`` filters entities on.

The installed frontend's Settings > Entities page is shown on the page host
(``page_host``) and used as a user does: its filters are set and its table is
read.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .page_host import HostedPage, PageReader, remaining

_ENTITIES = "src/panels/config/entities/ha-config-entities.ts"
_SEARCH_JS = r"""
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
    """The Entities page's filters."""

    def __init__(self, page: HostedPage) -> None:
        super().__init__(page, _ENTITIES, script=_SEARCH_JS)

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
