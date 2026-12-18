"""``ha_get_logs(source='fault_log')`` — Home Assistant's native-crash dump.

HA Core's ``__main__`` enables :mod:`faulthandler` on ``home-assistant.log.fault``
in the config root. faulthandler writes only on a native fatal signal (SIGSEGV,
SIGABRT, SIGBUS, SIGILL, SIGFPE, or a Python fatal error): the process dies
before any logging runs, so the per-thread Python traceback it dumps reaches
neither journald nor ``home-assistant.log``. No other ``ha_get_logs`` source can
show it (issue #2373).

The file is opened in append mode on every start, so on a healthy install it
exists and is empty; each crash appends one block that opens with a
``Fatal Python error: ...`` line followed by one traceback per thread. A block
is only readable in its original line order, so unlike the line-oriented
raw-text sources this one orders whole blocks and pages through the result
with ``offset`` instead of reversing lines.

"""

from typing import Any, Literal

from ..errors import ErrorCode, create_error_response
from .component_advice import component_unusable_warning
from .component_api import ask_component, get_component_caps
from .helpers import raise_tool_error
from .log_common import (
    DEFAULT_LOG_LIMIT,
    SUPERVISOR_SEARCH_WINDOW_LINES,
    _coerce_limit,
)

# Lines tailed from the file per call, independent of ``limit``. A single dump
# lists every thread, so it routinely runs past a 100-line ``limit``; tailing
# only ``limit`` lines would cut off the ``Fatal Python error`` header that
# names the signal. The window is the same one the other raw-text sources use
# for a search, and ``offset`` pages through it.
FAULT_LOG_WINDOW_LINES = SUPERVISOR_SEARCH_WINDOW_LINES

# faulthandler opens every dump with this line, so it delimits crash blocks.
_FATAL_MARKER = "Fatal Python error:"

_NO_CRASH_MESSAGE = (
    "No native crash recorded: home-assistant.log.fault is empty. Ordinary "
    "Python errors never land here; use source='system' or source='error_log' "
    "for those."
)


def _no_crash(data: dict[str, Any], total_lines: int) -> dict[str, Any]:
    data.update(
        crash_recorded=False,
        log="",
        total_lines=total_lines,
        returned_lines=0,
        has_more=False,
        message=_NO_CRASH_MESSAGE,
    )
    return data


def _split_blocks(lines: list[str]) -> list[list[str]]:
    """Group the window into crash blocks, each opening with the fatal marker.

    Lines before the first marker are the tail of a block whose header fell
    outside the window; they form a leading partial block so nothing is lost.
    """
    blocks: list[list[str]] = []
    current: list[str] = []
    for line in lines:
        if line.startswith(_FATAL_MARKER) and current:
            blocks.append(current)
            current = []
        current.append(line)
    if current:
        blocks.append(current)
    return blocks


def _shape_crash_page(
    data: dict[str, Any],
    lines: list[str],
    *,
    limit: int,
    offset: int,
    search: str | None,
    order: Literal["newest", "oldest"],
) -> dict[str, Any]:
    """Order whole crash blocks, then page through the flattened text.

    ``order='newest'`` puts the latest block first; every block keeps its own
    line order so the traceback stays readable. ``search`` selects whole
    blocks (any line matching) rather than lines, so a hit inside a traceback
    still comes back with its ``Fatal Python error`` header and the rest of
    the frames. ``offset``/``limit`` slice the assembled text from its start,
    and ``has_more``/``next_offset`` continue it.
    """
    blocks = _split_blocks(lines)
    fatal_blocks = sum(1 for block in blocks if block[0].startswith(_FATAL_MARKER))
    if order == "newest":
        blocks.reverse()

    filters_applied: dict[str, str] = {}
    if search:
        search_lower = search.lower()
        blocks = [b for b in blocks if any(search_lower in ln.lower() for ln in b)]
        filters_applied["search"] = search
    matched_blocks = len(blocks)
    flat = [line for block in blocks for line in block]

    page = flat[offset : offset + limit]
    has_more = offset + limit < len(flat)
    data.update(
        crash_recorded=True,
        log="\n".join(page),
        returned_lines=len(page),
        fatal_error_blocks_in_window=fatal_blocks,
        has_more=has_more,
    )
    if has_more:
        data["next_offset"] = offset + limit
        # Carry the active filter: the next page must slice the same
        # filtered block list, or offset lands in unrelated blocks.
        search_arg = f", search={search!r}" if search else ""
        data["pagination_hint"] = (
            f"ha_get_logs(source='fault_log', offset={offset + limit}, "
            f"limit={limit}, order='{order}'{search_arg})"
        )
    if filters_applied:
        data["filters_applied"] = filters_applied
        data["matched_blocks"] = matched_blocks
    return data


class FaultLogSourceMixin:
    """``fault_log`` source, mixed into ``LogTools``."""

    _client: Any

    async def _get_fault_log(
        self,
        limit: int | None = None,
        search: str | None = None,
        offset: int = 0,
        order: Literal["newest", "oldest"] = "newest",
    ) -> dict[str, Any]:
        """Read ``home-assistant.log.fault`` through the component.

        Always tails :data:`FAULT_LOG_WINDOW_LINES` from the file; ``order``
        arranges whole crash blocks, ``search`` keeps the blocks that mention
        the term, and ``offset``/``limit`` page through the assembled text. An absent or
        empty file is the healthy state and returns success with
        ``crash_recorded=False`` rather than an error.
        """
        effective_limit = _coerce_limit(
            limit, default=DEFAULT_LOG_LIMIT, suggestion_example="100"
        )
        result = await ask_component(
            self._client, "fault_log", lines=FAULT_LOG_WINDOW_LINES
        )
        if result is None:
            warning = component_unusable_warning(
                await get_component_caps(self._client),
                "the fault log could not be read",
            )
            raise_tool_error(
                create_error_response(ErrorCode.COMPONENT_NOT_INSTALLED, warning)
            )
        if "error" in result:
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    str(result["error"]),
                    suggestions=[
                        f"Check that {result['path']} is readable by Home Assistant"
                    ],
                )
            )

        data: dict[str, Any] = {
            "success": True,
            "source": "fault_log",
            "path": result["path"],
            "limit": effective_limit,
            "offset": offset,
            "order": order,
            "window_lines": FAULT_LOG_WINDOW_LINES,
        }
        content = result.get("content")
        lines = content.splitlines() if isinstance(content, str) else []
        # The component's count of the file's lines, before it took the tail.
        total_lines = result["total_lines"]
        if isinstance(result.get("modified"), str):
            data["modified"] = result["modified"]

        if not any(line.strip() for line in lines):
            return _no_crash(data, total_lines=total_lines)
        data["total_lines"] = total_lines
        # Older blocks beyond the window are unreachable by offset; say so.
        data["window_truncated"] = bool(result.get("truncated", False))
        return _shape_crash_page(
            data,
            lines,
            limit=effective_limit,
            offset=offset,
            search=search,
            order=order,
        )
