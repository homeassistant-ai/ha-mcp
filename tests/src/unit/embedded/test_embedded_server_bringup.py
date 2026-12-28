"""Bounded startup and shutdown of the embedded server worker."""

from __future__ import annotations

import asyncio
import sys
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from types import ModuleType
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import embedded_server as es

from .._embedded_server_core import (
    ImportHook,
    new_manager,
    server_options,
    shorten,
    worker_gone,
)
from .._embedded_server_core import embedded_server_env as embedded_server_env
from .._embedded_server_core import import_hook as import_hook

pytestmark = [
    pytest.mark.usefixtures("embedded_server_env", "socket_enabled"),
    pytest.mark.loop_debug,
]


async def wait_for(hass: HomeAssistant, event: threading.Event) -> None:
    assert await hass.async_add_executor_job(event.wait, 30), "never happened"


async def cancelled(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.wait([task])
    with suppress(asyncio.CancelledError):
        task.result()


# -- a worker that will not stop ---------------------------------------------


async def wedged_worker(
    hass: HomeAssistant, hook: ImportHook, monkeypatch: pytest.MonkeyPatch
) -> es.EmbeddedServerManager:
    """A worker wedged in its import and stopped: left behind after a bounded join."""
    shorten(monkeypatch, stop_join=0.3)
    hook.block("ha_mcp.server")
    mgr, _entry = await new_manager(hass, token=True, options=server_options())
    first = asyncio.create_task(mgr.async_start())
    await wait_for(hass, hook.entered)
    await mgr.async_stop()
    await cancelled(first)
    return mgr


async def test_stopping_a_worker_wedged_in_its_import_is_bounded(
    hass: HomeAssistant,
    import_hook: ImportHook,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Home Assistant shutdown must not wait for a worker stuck in a cold import."""
    mgr = await wedged_worker(hass, import_hook, monkeypatch)

    assert "did not stop within" in caplog.text
    assert not mgr.is_running
    import_hook.release.set()
    await worker_gone()


# -- how long a start waits for its server -----------------------------------


@asynccontextmanager
async def stuck_in_import(
    hass: HomeAssistant,
    hook: ImportHook,
    monkeypatch: pytest.MonkeyPatch,
    **waits: float,
) -> AsyncIterator[es.EmbeddedServerManager]:
    shorten(monkeypatch, stop_join=0.3, ready_poll=0.05, **waits)
    hook.block("ha_mcp.server")
    mgr, _entry = await new_manager(hass, token=True, options=server_options())
    try:
        yield mgr
    finally:
        hook.release.set()
        await worker_gone()


async def test_a_start_with_no_progress_is_stopped_naming_its_phase(
    hass: HomeAssistant, import_hook: ImportHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wedged worker is told apart from a slow one by the absence of progress."""
    async with stuck_in_import(hass, import_hook, monkeypatch, ready_stall=0.5) as mgr:
        with pytest.raises(es.EmbeddedServerError, match="no startup progress") as err:
            await mgr.async_start()

    assert "importing the server package" in str(err.value)
    assert not mgr.is_running


@asynccontextmanager
async def progress(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    """Modules keep landing in ``sys.modules``, as a slow cold import's do."""

    async def land_modules() -> None:
        for count in range(1000):
            name = f"_embedded_progress_probe_{count}"
            monkeypatch.setitem(sys.modules, name, ModuleType(name))
            await asyncio.sleep(0.1)

    task = asyncio.create_task(land_modules())
    try:
        yield
    finally:
        await cancelled(task)


async def test_progress_keeps_a_slow_start_alive_past_the_stall_budget(
    hass: HomeAssistant, import_hook: ImportHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cold import took minutes on slow hardware; giving up on it created the
    orphaned worker and the port collision of #1904."""
    # A budget a busy runner's own loop pauses cannot eat, waited out 1.5 times.
    async with stuck_in_import(hass, import_hook, monkeypatch, ready_stall=3.0) as mgr:
        async with progress(monkeypatch):
            start = asyncio.create_task(mgr.async_start())
            await wait_for(hass, import_hook.entered)
            await asyncio.sleep(4.5)
            assert not start.done(), "gave up while the start was progressing"
            import_hook.release.set()
            await asyncio.wait_for(start, timeout=60)
        assert mgr.is_running
        await mgr.async_stop()


async def test_the_total_cap_fires_despite_progress(
    hass: HomeAssistant, import_hook: ImportHook, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with (
        stuck_in_import(
            hass, import_hook, monkeypatch, ready_stall=10.0, ready_cap=1.0
        ) as mgr,
        progress(monkeypatch),
    ):
        with pytest.raises(es.EmbeddedServerError, match="within 1s"):
            await mgr.async_start()
