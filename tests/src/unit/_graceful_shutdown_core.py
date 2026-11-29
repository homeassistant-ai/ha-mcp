"""Run the standalone HTTP entry point with real signal handling and cleanup.

The test server replaces the network listener so the test controls when the
server stops. The entry point still handles signals and chooses its exit code.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import threading
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from ha_mcp.__main__ import main_web, reset_main_runtime
from ha_mcp._vendor.fastmcp import FastMCP


async def returns() -> None:
    """A server that ends on its own, as one does when its client goes away."""


@dataclass
class InProcessServer:
    """The server an entry point builds, reduced to what shutdown touches."""

    serve: Callable[[], Awaitable[None]] = returns
    on_close: Callable[[], Awaitable[None]] | None = None
    mcp: FastMCP = field(default_factory=lambda: FastMCP("test"))
    started_with: list[dict[str, Any]] = field(default_factory=list)
    closes: int = 0

    async def run_async(self, **kwargs: Any) -> None:
        self.started_with.append(kwargs)
        await self.serve()

    async def close(self) -> None:
        self.closes += 1
        if self.on_close is not None:
            await self.on_close()


@contextlib.contextmanager
def signal_handlers_restored() -> Iterator[None]:
    """Put pytest's SIGTERM / SIGINT handlers back after an entry point set its own."""
    saved = {
        signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        yield
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)


@dataclass
class EntryPoints:
    """Run the standalone HTTP entry point with a controlled server transport."""

    monkeypatch: pytest.MonkeyPatch

    def install(self, server: InProcessServer) -> None:
        patch = self.monkeypatch
        patch.setattr(server.mcp, "run_async", server.run_async)
        reset_main_runtime()
        patch.setattr("ha_mcp.__main__.create_server", lambda: server)
        patch.setattr("ha_mcp.__main__.setup_logging", lambda *a, **kw: None)
        # Process-wide state a run leaves behind, put back after the test.
        access_log = logging.getLogger("uvicorn.access")
        patch.setattr(access_log, "filters", list(access_log.filters))

    def web(self, server: InProcessServer) -> None:
        """Run ``ha-mcp-web`` serving ``server``."""
        self.install(server)
        with signal_handlers_restored():
            main_web()


@pytest.fixture
def entry_points(monkeypatch: pytest.MonkeyPatch) -> Iterator[EntryPoints]:
    """The entry points, configured for a standard install with the settings UI off."""
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://homeassistant.invalid:8123")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "test-token")
    monkeypatch.setenv("HA_MCP_DISABLE_SETTINGS_UI", "1")
    for name in ("MCP_HOST", "MCP_PORT", "MCP_SECRET_PATH"):
        monkeypatch.delenv(name, raising=False)
    try:
        yield EntryPoints(monkeypatch)
    finally:
        reset_main_runtime()


class StartedThreads:
    """The threads started since the test began."""

    def __init__(self) -> None:
        self.before = set(threading.enumerate())

    def started(self) -> list[threading.Thread]:
        return [t for t in threading.enumerate() if t not in self.before]

    def watchdogs(self) -> list[threading.Timer]:
        """The timers armed and not yet fired or cancelled."""
        return [t for t in self.started() if isinstance(t, threading.Timer)]

    def finish(self) -> None:
        """Cancel the armed timers and wait for every started thread to end."""
        for thread in self.started():
            if isinstance(thread, threading.Timer):
                thread.cancel()
            thread.join(timeout=5)


@pytest.fixture
def started_threads() -> Iterator[StartedThreads]:
    """The threads a test starts, ended before Core checks none is left."""
    threads = StartedThreads()
    try:
        yield threads
    finally:
        threads.finish()


class SignalledServer(InProcessServer):
    """A server that receives ``signum`` once it runs, then serves until cancelled."""

    def __init__(self, signum: int) -> None:
        super().__init__(serve=self.serve_until_cancelled)
        self.signum = signum
        self.cancelled = False

    async def serve_until_cancelled(self) -> None:
        signal.raise_signal(self.signum)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
