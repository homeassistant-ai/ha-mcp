"""Continuation for a component-backed Recorder page."""

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, FiniteFloat

LOGBOOK_CURSOR_PREFIX = "logbook:"


class LogbookCursor(BaseModel):
    hours_back: int = Field(default=1, ge=1)
    # The window's start when start_time set it; hours_back sets it otherwise.
    start: datetime | None = None
    # None until a call has counted to the end of the window.
    total: int | None = Field(ge=0)
    # Matches counted so far, shown when total is None.
    lower_bound: int = Field(default=0, ge=0)
    scope: dict[str, Any] = Field(default_factory=dict)
    end: datetime
    order: Literal["newest", "oldest"]
    search: str | None
    after: tuple[FiniteFloat, Literal[0, 1], int]
    seen: int = Field(ge=0)
    skip: int = Field(ge=0)
    # Older cursors did not record this. Let their raw continuation run to exhaustion.
    open_at_count: bool = True

    def token(self) -> str:
        return LOGBOOK_CURSOR_PREFIX + self.model_dump_json()

    def continues(
        self, scope: dict[str, Any], order: str, search: str | None, end: datetime
    ) -> bool:
        """Whether a call with these arguments asks for this cursor's next page."""
        asked = (scope, order, search, end)
        return asked == (self.scope, self.order, self.search, self.end)

    @classmethod
    def parse(cls, value: str) -> LogbookCursor:
        return cls.model_validate_json(value.removeprefix(LOGBOOK_CURSOR_PREFIX))


type PageFetch = Callable[[dict[str, Any], dict[str, Any]], Awaitable[dict[str, Any]]]

# HA-MCP policy: cap recorder pages per tool call, including probes for a total.
MAX_PAGE_READS = 16


async def fill_logbook_page(
    fetch: PageFetch,
    command: dict[str, Any],
    request: dict[str, Any],
    page: dict[str, Any],
    cursor: LogbookCursor | None,
    *,
    count_ahead: bool = True,
) -> dict[str, Any]:
    """Fill one page, then count on for a total, within ``MAX_PAGE_READS``.

    The result continues from where the page filled; the reads after that only
    count, and ``count_ahead=False`` skips them.
    """
    entries: list[dict[str, Any]] = []
    before = cursor.seen if cursor else 0
    seen = before
    total = cursor.total if cursor else None
    lower = cursor.lower_bound if cursor else 0
    continuation = None
    for index in range(MAX_PAGE_READS):
        if total is None and page["total"] is not None:
            total = seen + page["total"]
        seen += page["matched"]
        lower = max(lower, seen)
        if total is not None and seen >= total and page.get("after"):
            # Rows were recorded after the cursor's count: count on from here.
            total = None
        elif total is not None and not page.get("after"):
            # The window ended here, so the matches seen are all of them.
            total = seen
        if continuation is None:
            entries.extend(page["entries"])
            if (
                len(entries) == request["limit"]
                or page.get("byte_limited")
                or not page.get("after")
                or index == MAX_PAGE_READS - 1
            ):
                continuation = {**page, "matched": seen - before}
        if (
            not page.get("after")
            or (continuation is not None and (total is not None or not count_ahead))
            or index == MAX_PAGE_READS - 1
        ):
            break
        counting = continuation is not None
        page = await fetch(
            command,
            {
                **request,
                "after": page["after"],
                "skip": page["skip"],
                "limit": request["limit"]
                if counting
                else request["limit"] - len(entries),
                "count_only": counting,
                "used_bytes": 0 if counting else page["used_bytes"],
            },
        )
    assert continuation is not None
    return {**continuation, "entries": entries, "total": total, "lower_bound": lower}
