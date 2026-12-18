"""Regression tests for issue #2127: worker-loop teardown and serve cleanup.

The embedded worker thread hand-rolls its loop lifecycle instead of using
``asyncio.run``, and its teardown skipped the runner's cancel-pending-tasks
step. Tasks the served stack leaves behind — WebSocket reader tasks parked in
``Connection.__aiter__``, sse_starlette's ``_shutdown_watcher`` poll — were
still pending when ``shutdown_asyncgens()`` ran, so it aclosed generators
mid-``__anext__`` (``RuntimeError: aclose(): asynchronous generator is
already running``) and ``loop.close()`` destroyed the survivors ("Task was
destroyed but it is pending!"), one error pair per entry reload.

The ``shutdown_server_resources`` tests use the real ``ha_mcp`` package (which
imports neither), monkeypatched at its own module seams.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock

import pytest

import custom_components.ha_mcp_tools.embedded_worker_teardown as wt
from custom_components.ha_mcp_tools.bundled_server import server_module

from .._embedded_server_core import bundled_server_modules as bundled_server_modules

pytestmark = pytest.mark.loop_debug


def _park_reader_and_watcher(
    loop: asyncio.AbstractEventLoop,
) -> tuple[dict[str, asyncio.Task[Any]], list[str]]:
    """Recreate the served stack's leftovers on ``loop`` and park them.

    ``reader`` drives an async generator and suspends mid-``__anext__`` —
    the shape of the WebSocket client's ``async for message in
    self.websocket`` over ``Connection.__aiter__``. ``watcher`` is a plain
    long sleep — the shape of sse_starlette's ``_shutdown_watcher`` poll.
    """
    tasks: dict[str, asyncio.Task[Any]] = {}
    events: list[str] = []

    async def stream() -> AsyncIterator[None]:
        try:
            while True:
                await asyncio.sleep(3600)
                yield None
        finally:
            events.append("generator finalized")

    async def reader() -> None:
        async for _ in stream():
            pass

    async def start() -> None:
        tasks["reader"] = asyncio.ensure_future(reader())
        tasks["watcher"] = asyncio.ensure_future(asyncio.sleep(3600))
        # Two scheduler passes: the reader enters the generator and parks at
        # its await, leaving the generator suspended inside __anext__.
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    loop.run_until_complete(start())
    return tasks, events


def test_teardown_cancels_pending_tasks_and_finalizes_generators() -> None:
    """The full teardown drains parked tasks without a single loop error.

    Both halves of the reported pair are discriminating: without the
    cancel-pending step, ``shutdown_asyncgens()`` acloses the reader's
    generator mid-``__anext__`` and reports ``RuntimeError`` through the
    loop's exception handler, and the watcher survives to ``loop.close()``
    still pending.
    """
    loop = asyncio.new_event_loop()
    errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    tasks, events = _park_reader_and_watcher(loop)

    wt.teardown_worker_loop(loop)

    assert loop.is_closed()
    assert tasks["reader"].cancelled()
    assert tasks["watcher"].cancelled()
    assert events == ["generator finalized"]
    assert errors == []


def test_teardown_with_nothing_pending_still_closes_the_loop() -> None:
    """An already-drained loop tears down without a task-cancellation pass."""
    loop = asyncio.new_event_loop()
    errors: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: errors.append(context))

    wt.teardown_worker_loop(loop)

    assert loop.is_closed()
    assert errors == []


def test_teardown_survives_a_task_that_raises_on_cancel(caplog) -> None:
    """A task that turns cancellation into its own error cannot stop teardown.

    The raise is reported (never silent) but the loop still finalizes and
    closes — the per-step guards in ``teardown_worker_loop`` and the
    exception sweep in ``_cancel_pending_tasks`` own this.
    """
    loop = asyncio.new_event_loop()

    async def defiant() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup went sideways") from None

    async def start() -> dict[str, asyncio.Task[Any]]:
        task = asyncio.ensure_future(defiant())
        await asyncio.sleep(0)
        return {"defiant": task}

    tasks = loop.run_until_complete(start())

    with caplog.at_level(logging.WARNING, logger=wt.__name__):
        wt.teardown_worker_loop(loop)

    assert loop.is_closed()
    assert tasks["defiant"].done()
    assert isinstance(tasks["defiant"].exception(), RuntimeError)
    assert "cleanup went sideways" in caplog.text


def drop_destroyed_pending(
    loop: asyncio.AbstractEventLoop, context: dict[str, Any]
) -> None:
    if context.get("message") != "Task was destroyed but it is pending!":
        loop.default_exception_handler(context)


def test_teardown_bounds_a_task_that_ignores_cancellation(monkeypatch, caplog) -> None:
    """A task that swallows cancellation is logged and abandoned, not joined.

    ``async_stop`` joins the worker thread for a fixed deadline, so the sweep
    must give up on stragglers after ``TEARDOWN_TIMEOUT_SECONDS``. Against an
    unbounded sweep this test does not fail an assertion — it hangs until the
    suite's timeout kills it, which is exactly the production hang it pins.
    """
    monkeypatch.setattr(wt, "TEARDOWN_TIMEOUT_SECONDS", 0.1)
    loop = asyncio.new_event_loop()
    tasks: dict[str, asyncio.Task[Any]] = {}

    async def stubborn() -> None:
        while True:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                continue

    async def start() -> None:
        tasks["stubborn"] = asyncio.ensure_future(stubborn())
        await asyncio.sleep(0)

    loop.run_until_complete(start())

    with caplog.at_level(logging.WARNING, logger=wt.__name__):
        wt.teardown_worker_loop(loop)
    # The abandoned task stays pending by design. When it is collected, asyncio
    # reports "Task was destroyed but it is pending!" (the exact signature this
    # fix removes from production) through the closed loop's handler; that one
    # message is expected here, anything else is still reported.
    loop.set_exception_handler(drop_destroyed_pending)

    assert loop.is_closed()
    assert not tasks["stubborn"].done()
    assert "ignored cancellation during worker-loop teardown" in caplog.text


# The server modules it loads are dropped after it, or a later start is warm.
@pytest.mark.usefixtures("bundled_server_modules")
async def test_shutdown_server_resources_runs_every_step(monkeypatch) -> None:
    """Listener stop, pool disconnect, and server close are all awaited."""
    ws_client = server_module("client.websocket_client")
    ws_listener = server_module("client.websocket_listener")

    stop_listener = AsyncMock(name="stop_websocket_listener")
    pool_disconnect = AsyncMock(name="websocket_manager.disconnect")
    monkeypatch.setattr(ws_listener, "stop_websocket_listener", stop_listener)
    monkeypatch.setattr(ws_client.websocket_manager, "disconnect", pool_disconnect)

    server = AsyncMock(name="server")

    await wt.shutdown_server_resources(server)

    stop_listener.assert_awaited_once()
    pool_disconnect.assert_awaited_once()
    server.close.assert_awaited_once()


# The server modules it loads are dropped after it, or a later start is warm.
@pytest.mark.usefixtures("bundled_server_modules")
async def test_shutdown_server_resources_bounded_abandons_a_swallowing_hang(
    monkeypatch, caplog
) -> None:
    """A hung step that swallows cancellation is abandoned, never joined.

    ``async_stop`` joins the worker thread for a fixed deadline, and the real
    cleanup stack swallows ``CancelledError`` at several layers — so the
    bound must cancel-and-abandon. Against the ``wait_for`` form this test
    hangs until the suite's timeout kills it: ``wait_for`` awaits the
    cancelled coroutine, and this step — like the real stack — eats the
    cancellation.
    """
    ws_client = server_module("client.websocket_client")
    ws_listener = server_module("client.websocket_listener")

    monkeypatch.setattr(wt, "TEARDOWN_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(ws_client.websocket_manager, "disconnect", AsyncMock())
    release = asyncio.Event()
    cancellation_seen = asyncio.Event()
    hang_task: asyncio.Task[Any] | None = None

    async def swallowing_hang() -> None:
        nonlocal hang_task
        hang_task = asyncio.current_task()
        while True:
            try:
                await release.wait()
                return
            except asyncio.CancelledError:
                cancellation_seen.set()
                continue

    monkeypatch.setattr(ws_listener, "stop_websocket_listener", swallowing_hang)

    try:
        with caplog.at_level(logging.WARNING, logger=wt.__name__):
            await wt.shutdown_server_resources_bounded(AsyncMock(name="server"))

        assert "Embedded resource cleanup timed out" in caplog.text
        # The abandon branch cancels before logging; the swallow must have
        # seen that cancellation, or a timeout-only implementation could
        # satisfy the assertion above.
        await asyncio.wait_for(cancellation_seen.wait(), timeout=1.0)
    finally:
        # Unblock and drain the abandoned task so it cannot leak past this
        # test, even when an assertion above fails.
        release.set()
        if hang_task is not None:
            await asyncio.wait_for(asyncio.shield(hang_task), timeout=1.0)


# The server modules it loads are dropped after it, or a later start is warm.
@pytest.mark.usefixtures("bundled_server_modules")
async def test_shutdown_server_resources_isolates_step_failures(
    monkeypatch,
) -> None:
    """A raising step is logged and the later steps still run."""
    ws_client = server_module("client.websocket_client")
    ws_listener = server_module("client.websocket_listener")

    stop_listener = AsyncMock(side_effect=RuntimeError("listener boom"))
    pool_disconnect = AsyncMock(side_effect=OSError("socket boom"))
    monkeypatch.setattr(ws_listener, "stop_websocket_listener", stop_listener)
    monkeypatch.setattr(ws_client.websocket_manager, "disconnect", pool_disconnect)

    server = AsyncMock(name="server")

    await wt.shutdown_server_resources(server)

    stop_listener.assert_awaited_once()
    pool_disconnect.assert_awaited_once()
    server.close.assert_awaited_once()
