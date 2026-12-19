"""A real ``hass``, server entries and worker import hooks.

The manager under test runs on Core's ``hass`` with a real server config entry
and a real access token. What is replaced is this component's own collaborator
for the worker thread: the import system hooks (``ImportHook``) that make a cold
``ha_mcp`` import slow or fail. The server, uvicorn and the listener are the
real ones.
"""

from __future__ import annotations

import asyncio
import importlib.abc
import importlib.machinery
import importlib.metadata
import importlib.util
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import aiohttp
import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import bundled_server
from custom_components.ha_mcp_tools import embedded_server as es
from custom_components.ha_mcp_tools.const import (
    BIND_HOST_LOOPBACK,
    DATA_ADMIN_TOKEN,
    OPT_BIND_HOST,
    OPT_SERVER_PORT,
)

from ._core_client import free_port
from ._server_entry import add_server_entry

PRIVATE_SERVER = "custom_components.ha_mcp_tools._bundled.ha_mcp"
WORKER_THREAD = "ha-mcp-server"
_WORKER_JOIN_SECONDS = 10


def cold_bundle(directory: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Load a second copy of the wheel loader so these files see a first start."""
    spec = importlib.util.spec_from_file_location(
        bundled_server.__name__, bundled_server.__file__
    )
    assert spec is not None and spec.loader is not None
    loader = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loader)
    monkeypatch.setattr(loader, "BUNDLE", directory)
    return loader


@contextmanager
def _server_modules_restored() -> Iterator[None]:
    """Drop the server modules loaded inside, keeping those loaded before."""
    saved = {
        name: module
        for name, module in sys.modules.items()
        if name == PRIVATE_SERVER or name.startswith(PRIVATE_SERVER + ".")
    }
    yield
    if config := sys.modules.get(PRIVATE_SERVER + ".config"):
        config.reset_embedded_connection()
        config.reset_global_settings()
    for name in [
        n
        for n in sys.modules
        if n == PRIVATE_SERVER or n.startswith(PRIVATE_SERVER + ".")
    ]:
        del sys.modules[name]
    sys.modules.update(saved)


@pytest.fixture
def bundled_server_modules() -> Iterator[None]:
    """Drop the server modules a test loads, so a later start in this process
    is cold and reads its settings."""
    with _server_modules_restored():
        yield


@pytest.fixture
def embedded_server_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep what a started worker changes in this process from the next test.

    The worker writes two variables into ``os.environ``, registers an embedded
    connection and, on a cold start, replaces the ``ha_mcp`` modules in
    ``sys.modules``: all of it is undone here. The pre-start checks run
    unstubbed: a stub here hid the shared-package regression test.
    """
    # Readiness is polled every 0.5s by default: a test pays it on every start.
    shorten(monkeypatch, ready_poll=0.05)
    for name in ("HA_MCP_CONFIG_DIR", "HA_MCP_EMBEDDED"):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    for name in ("HOMEASSISTANT_URL", "HOMEASSISTANT_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with _server_modules_restored():
        yield
        workers = [w for w in threading.enumerate() if w.name == WORKER_THREAD]
        for worker in workers:
            worker.join(timeout=_WORKER_JOIN_SECONDS)
        if any(worker.is_alive() for worker in workers):
            # Restoring the module cache under a worker still importing breaks it.
            pytest.fail(
                f"an {WORKER_THREAD} worker still runs after "
                f"{_WORKER_JOIN_SECONDS}s; the ha_mcp module cache is left as it is",
                pytrace=False,
            )


def shorten(monkeypatch: pytest.MonkeyPatch, **seconds: float) -> None:
    """Shrink the manager's waits (``stop_join``, ``ready_stall`` ...) for a test."""
    names = {
        "stop_join": "_STOP_JOIN_TIMEOUT_SECONDS",
        "ready_stall": "READY_STALL_TIMEOUT_SECONDS",
        "ready_cap": "READY_TOTAL_CAP_SECONDS",
        "ready_poll": "READY_POLL_INTERVAL_SECONDS",
    }
    for key, value in seconds.items():
        monkeypatch.setattr(es, names[key], value)


async def issue_admin_token(hass: HomeAssistant) -> str:
    """A long-lived access token of an administrator, as the server runs with."""
    user = await hass.auth.async_create_user(
        "HA-MCP server", group_ids=[GROUP_ID_ADMIN]
    )
    refresh_token = await hass.auth.async_create_refresh_token(
        user,
        client_name="HA-MCP",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=365),
    )
    return hass.auth.async_create_access_token(refresh_token)


def server_options(**extra: Any) -> dict[str, Any]:
    """Options that make the server listen on a free loopback port."""
    return {OPT_BIND_HOST: BIND_HOST_LOOPBACK, OPT_SERVER_PORT: free_port(), **extra}


async def new_manager(
    hass: HomeAssistant,
    *,
    token: bool = False,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
) -> tuple[es.EmbeddedServerManager, Any]:
    """A manager on a server entry; ``token`` gives the entry a working credential."""
    entry_data = dict(data or {})
    if token:
        entry_data[DATA_ADMIN_TOKEN] = await issue_admin_token(hass)
    entry = add_server_entry(hass, data=entry_data, options=options)
    return es.EmbeddedServerManager(hass, entry), entry


@asynccontextmanager
async def running_server(
    hass: HomeAssistant,
    *,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
) -> AsyncIterator[tuple[es.EmbeddedServerManager, Any]]:
    """A manager whose real worker serves on a free loopback port; stopped on exit."""
    manager, entry = await new_manager(
        hass, token=True, options=server_options(**(options or {})), data=data
    )
    try:
        await manager.async_start()
        yield manager, entry
    finally:
        await manager.async_stop()


async def http_get(port: int, path: str) -> tuple[int, str]:
    """Status and body of a plain GET on the loopback ``port``."""
    url = f"http://127.0.0.1:{port}{path}"
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        return response.status, await response.text()


async def worker_gone() -> None:
    """Wait until no server worker thread is alive."""
    for _ in range(200):
        if not any(
            t.name == WORKER_THREAD and t.is_alive() for t in threading.enumerate()
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("a server worker thread is still alive")


class _PatchingLoader(importlib.abc.Loader):
    def __init__(
        self, real: importlib.abc.Loader, patch: Callable[[Any], None]
    ) -> None:
        self._real = real
        self._patch = patch

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType | None:
        return self._real.create_module(spec)

    def exec_module(self, module: ModuleType) -> None:
        self._real.exec_module(module)
        self._patch(module)


class ImportHook(importlib.abc.MetaPathFinder):
    """Acts on the worker thread's first import of a chosen ``ha_mcp`` module.

    Only a cold import reaches it: the module is in ``sys.modules`` otherwise.
    The fixture starts these tests with a cold server module cache.
    """

    def __init__(self) -> None:
        self._rules: dict[str, Callable[[str, Any], Any]] = {}
        self.entered = threading.Event()
        self.release = threading.Event()

    def find_spec(self, fullname: str, path: Any, target: Any = None) -> Any:
        rule = self._rules.get(
            fullname.removeprefix("custom_components.ha_mcp_tools._bundled.")
        )
        if rule is None or threading.current_thread().name != WORKER_THREAD:
            return None
        return rule(fullname, path)

    def clear(self) -> None:
        """Forget every rule."""
        self._rules.clear()

    def block(self, name: str) -> None:
        """Hold the first worker that imports ``name`` until ``release`` is set."""

        def rule(_fullname: str, _path: Any) -> Any:
            if not self.entered.is_set():
                self.entered.set()
                self.release.wait(timeout=30)
            return None

        self._rules[name] = rule

    def fail(self, name: str, error: BaseException) -> None:
        """Make importing ``name`` raise ``error``."""

        def rule(_fullname: str, _path: Any) -> Any:
            raise error

        self._rules[name] = rule

    def after(self, name: str, patch: Callable[[Any], None]) -> None:
        """Run ``patch`` on the real module ``name`` right after it is imported."""

        def rule(fullname: str, path: Any) -> Any:
            spec = importlib.machinery.PathFinder.find_spec(fullname, path)
            if spec is None or spec.loader is None:
                return None
            spec.loader = _PatchingLoader(spec.loader, patch)
            return spec

        self._rules[name] = rule


@pytest.fixture
def import_hook(
    embedded_server_env: None, monkeypatch: pytest.MonkeyPatch
) -> Iterator[ImportHook]:
    """An ``ImportHook`` in front of every other import finder."""
    # Model a fresh Core process for the worker imports selected by this fixture.
    # embedded_server_env owns restoration after its worker joins.
    for name in tuple(sys.modules):
        if name == PRIVATE_SERVER or name.startswith(PRIVATE_SERVER + "."):
            del sys.modules[name]
    hook = ImportHook()
    monkeypatch.setattr(sys, "meta_path", [hook, *sys.meta_path])
    yield hook
    hook.release.set()
