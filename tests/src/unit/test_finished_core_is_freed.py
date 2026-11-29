"""Finished tests' Home Assistant instances and MCP servers are freed during the run.

Each unit test gets its own ``hass``, and many build their own server. These
kept finished ones alive for the rest of a worker's run, so its memory grew
with every test:

- aiohttp's middleware cache, which holds the app (and its ``hass``) of every
  test that sent a request to one of Core's routes;
- the session-long mocks Core's test plugin puts in place of two functions
  Core calls with ``hass`` (the HTTP client session's resolver and the
  network adapters), which record every call;
- the caches FastMCP and its dependency injection key on each tool function,
  where a tool that closes over its server keeps the whole server;
- the ``gc.freeze()`` Core's test plugin runs at the start of each module,
  which froze the previous module's last instance while Core's one-slot
  caches (the registry getters, for one) still pointed at it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_REPO = Path(__file__).resolve().parents[3]

_MODULES = 3

_RECORD = """
FINISHED: list = []
SERVERS: list = []
"""

_SERVES_A_REQUEST = """
import weakref

from homeassistant.components import network
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import FastMCP

import record


async def test_serves_a_request(hass, hass_client, socket_enabled):
    assert await async_setup_component(hass, "api", {})
    client = await hass_client()
    assert (await client.get("/api/")).status == 200
    async_get_clientsession(hass)
    assert network.async_get_loaded_adapters(hass)
    record.FINISHED.append(weakref.ref(hass))

    server = FastMCP("finished")

    @server.tool
    def name() -> str:
        return server.name

    assert (await server.call_tool("name", {})).structured_content
    record.SERVERS.append(weakref.ref(server))
"""

_COUNT = """
import gc

import record


def test_finished_instances_are_freed():
    gc.collect()
    live = sum(ref() is not None for ref in record.FINISHED)
    # Core's one-slot caches may still hold the latest instance.
    assert len(record.FINISHED) == {modules} and live <= 1, live
    servers = sum(ref() is not None for ref in record.SERVERS)
    assert len(record.SERVERS) == {modules} and servers == 0, servers
"""


def test_finished_tests_home_assistant_and_server_are_freed(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker's memory grows with every test, and a full local run starves
    the machine, when finished tests' Home Assistant instances or MCP servers
    stay alive."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest(
        'pytest_plugins = ["pytest_homeassistant.plugins", '
        '"tests.release_finished_core"]\n'
    )
    modules = {f"test_m{i}": _SERVES_A_REQUEST for i in range(_MODULES)}
    pytester.makepyfile(
        record=_RECORD, test_z=_COUNT.format(modules=_MODULES), **modules
    )
    # The inner run's directory has no ``pyproject.toml``, so it repeats the
    # entry points the repository's own configuration turns off.
    result = pytester.runpytest_subprocess(
        "-p",
        "no:pytest_homeassistant",
        "-p",
        "no:respx",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
        "-o",
        "asyncio_mode=auto",
    )
    result.assert_outcomes(passed=_MODULES + 1)
