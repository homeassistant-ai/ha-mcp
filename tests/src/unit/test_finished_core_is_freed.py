"""Finished tests' Home Assistant instances and MCP servers are freed during the run.

Each unit test gets its own ``hass``, and many build their own server. These
kept finished ones alive for the rest of a worker's run, so its memory grew
with every test:

- aiohttp's middleware cache, which holds the app (and its ``hass``) of every
  test that sent a request to one of Core's routes;
- the session-long mocks Core's test plugin puts in place of two functions
  Core calls with ``hass`` (the HTTP client session's resolver and the
  network adapters), which record every call;
- the caches FastMCP keys on each tool function, where a tool that closes
  over its server keeps the whole server. Before 0.6.3, ``uncalled_for``
  (FastMCP's dependency injection) kept them too.

Core's test plugin freezes the previous module's last instance, which Core's
one-slot caches still hold when the next module starts, so each inner module
runs two tests and the check is on the first one's instance. The process's
first instance stays alive whatever this plugin clears, so a warm-up module
takes it.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_REPO = Path(__file__).resolve().parents[3]

_MODULES = 3

_RECORD = """
import weakref

from homeassistant.components import network
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import FastMCP

FIRST: list = []
SERVERS: list = []


async def serve(hass, hass_client):
    assert await async_setup_component(hass, "api", {})
    client = await hass_client()
    assert (await client.get("/api/")).status == 200
    async_get_clientsession(hass)
    assert network.async_get_loaded_adapters(hass)

    server = FastMCP("finished")

    @server.tool
    def name() -> str:
        return server.name

    assert (await server.call_tool("name", {})).structured_content
    SERVERS.append(weakref.ref(server))
"""

_WARM_UP = """
import record


async def test_warm_up(hass, hass_client, socket_enabled):
    await record.serve(hass, hass_client)
"""

_SERVES_TWICE = """
import weakref

import record


async def test_first(hass, hass_client, socket_enabled):
    await record.serve(hass, hass_client)
    record.FIRST.append(weakref.ref(hass))


async def test_second(hass, hass_client, socket_enabled):
    await record.serve(hass, hass_client)
"""

_COUNT = """
import gc

import record


def test_finished_instances_are_freed():
    gc.collect()
    live = sum(ref() is not None for ref in record.FIRST)
    assert len(record.FIRST) == {modules} and live == 0, f"{{live}} first instances alive"
    servers = sum(ref() is not None for ref in record.SERVERS)
    assert len(record.SERVERS) == 2 * {modules} + 1 and servers == 0, f"{{servers}} servers alive"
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
    modules = {f"test_m{i}": _SERVES_TWICE for i in range(_MODULES)}
    pytester.makepyfile(
        record=_RECORD,
        test_a_warm_up=_WARM_UP,
        test_z=_COUNT.format(modules=_MODULES),
        **modules,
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
    result.assert_outcomes(passed=2 * _MODULES + 2)
