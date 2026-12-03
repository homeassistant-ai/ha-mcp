"""Collecting and shaping an app's WebSocket messages for ``ha_manage_app``."""

from __future__ import annotations

import asyncio
import json
import re
import ssl
import time
from typing import Any

from ha_mcp._vendor import websockets
from ha_mcp._vendor.websockets.asyncio.client import ClientConnection

from .coercion import ANSI_ESCAPE_RE

# Substrings that flag a WebSocket message as "signal" for the summarize pass.
# Keep conservative: false negatives get elided, false positives just mean
# no elision. Case-insensitive match on the JSON-stringified message.
_SIGNAL_PATTERNS = re.compile(
    r"(?:^|[^A-Za-z])(INFO|WARN(?:ING)?|ERROR|FATAL|FAIL(?:ED|URE)?|EXCEPTION|"
    r"TRACEBACK|Configuration is valid|Successfully|unsuccessful|exit|"
    r"returncode|Compiling|Linking)",
    re.IGNORECASE,
)

# Consecutive non-signal messages needed to trigger elision. Below this,
# the run passes through untouched.
_SUMMARIZE_RUN_THRESHOLD = 10

# Messages preserved verbatim at each end of an elided run for context.
_SUMMARIZE_CONTEXT_KEEP = 2


def slice_ws_messages(
    messages: list[Any],
    offset: int,
    limit: int | None,
) -> tuple[list[Any], dict[str, Any]]:
    """Apply offset/limit to a collected WebSocket message list.

    Returns ``(sliced_messages, pagination_metadata)``. Pagination metadata
    is always returned so the response shape is stable regardless of whether
    offset/limit were applied.
    """
    total_collected = len(messages)
    offset = max(offset, 0)
    if offset > total_collected:
        sliced: list[Any] = []
    elif limit is None:
        sliced = messages[offset:]
    else:
        limit = max(limit, 0)
        sliced = messages[offset : offset + limit]

    pagination: dict[str, Any] = {
        "total_collected": total_collected,
        "offset": offset,
        "returned": len(sliced),
    }
    if limit is not None:
        pagination["limit"] = limit
    return sliced, pagination


def _is_signal_message(msg: Any) -> bool:
    """Return True if ``msg`` looks like a log line or terminal event worth keeping.

    The heuristic errs toward keeping messages — false positives just mean
    a run doesn't get elided.
    """
    if isinstance(msg, (dict, list)):
        serialized = json.dumps(msg, default=str)
    else:
        serialized = str(msg)
    return bool(_SIGNAL_PATTERNS.search(serialized[:2000]))


def summarize_ws_messages(
    messages: list[Any],
    *,
    run_threshold: int = _SUMMARIZE_RUN_THRESHOLD,
    context_keep: int = _SUMMARIZE_CONTEXT_KEEP,
) -> tuple[list[Any], dict[str, Any]]:
    """Collapse runs of non-signal WebSocket messages into elision markers.

    Each run of ≥ ``run_threshold`` consecutive non-signal entries becomes:
    ``context_keep`` originals, one elision dict
    ``{"elided": N, "note": "..."}``, then ``context_keep`` originals.
    Signal messages always pass through unchanged.
    """
    result: list[Any] = []
    run_start: int | None = None
    elided_total = 0

    def flush(run_end: int) -> None:
        nonlocal elided_total
        assert run_start is not None
        run_len = run_end - run_start
        if run_len >= run_threshold:
            result.extend(messages[run_start : run_start + context_keep])
            elided_count = run_len - 2 * context_keep
            result.append(
                {
                    "elided": elided_count,
                    "note": (
                        f"{elided_count} non-signal messages elided; "
                        "pass summarize=False for full output"
                    ),
                }
            )
            result.extend(messages[run_end - context_keep : run_end])
            elided_total += elided_count
        else:
            result.extend(messages[run_start:run_end])

    for i, msg in enumerate(messages):
        if _is_signal_message(msg):
            if run_start is not None:
                flush(i)
                run_start = None
            result.append(msg)
        elif run_start is None:
            run_start = i

    if run_start is not None:
        flush(len(messages))

    return result, {
        "original_count": len(messages),
        "summarized_count": len(result),
        "elided_count": elided_total,
    }


async def _collect_ws_messages_loop(
    ws: ClientConnection,
    collection_cap: int,
    timeout: int | float,
    wait_for_close: bool,
    caller_capped: bool,
    start_time: float,
    max_size: int,
) -> tuple[list[str], int, str]:
    """Collect messages from an open WebSocket until a stop condition is met."""
    collected: list[str] = []
    total_size = 0
    while True:
        remaining = timeout - (time.monotonic() - start_time)
        if remaining <= 0:
            return collected, total_size, "timeout"
        if len(collected) >= collection_cap:
            # Distinguish caller-set cap from the global safety ceiling so an
            # agent reading the response can tell "I capped this" from
            # "ha-mcp's hard ceiling kicked in".
            return (
                collected,
                total_size,
                "message_limit" if caller_capped else "safety_ceiling",
            )
        if total_size >= max_size:
            return collected, total_size, "size_limit"
        recv_timeout = remaining if wait_for_close else min(remaining, 2.0)
        try:
            message = await asyncio.wait_for(ws.recv(), timeout=recv_timeout)
        except TimeoutError:
            return collected, total_size, "silence" if not wait_for_close else "timeout"
        except websockets.exceptions.ConnectionClosed:
            return collected, total_size, "server_closed"
        if isinstance(message, bytes):
            continue
        clean = ANSI_ESCAPE_RE.sub("", message)
        collected.append(clean)
        total_size += len(clean)


async def run_ws_session(
    ws_url: str,
    headers: dict[str, str],
    body: dict[str, Any] | list[Any] | str | None,
    collection_cap: int,
    timeout: int,
    wait_for_close: bool,
    caller_capped: bool,
    ssl_context: ssl.SSLContext | None,
    max_size: int,
) -> tuple[list[str], int, str, float]:
    """Connect to a WebSocket URL, optionally send body, collect messages.

    Returns (collected, total_size, close_reason, elapsed_seconds).
    Exceptions from the WebSocket handshake or OS-level connect propagate to
    the caller, which maps them to structured ToolErrors.
    """
    start_time = time.monotonic()
    async with websockets.connect(
        ws_url,
        additional_headers=headers,
        ping_interval=20,
        ping_timeout=10,
        max_size=5 * 1024 * 1024,  # 5MB max per message
        open_timeout=10,
        close_timeout=5,
        ssl=ssl_context,
    ) as ws:
        if body is not None:
            await ws.send(
                json.dumps(body) if isinstance(body, dict | list) else str(body)
            )
        collected, total_size, close_reason = await _collect_ws_messages_loop(
            ws,
            collection_cap,
            timeout,
            wait_for_close,
            caller_capped,
            start_time,
            max_size,
        )
    return collected, total_size, close_reason, round(time.monotonic() - start_time, 2)
