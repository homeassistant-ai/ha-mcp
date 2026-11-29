"""Free each finished test's Home Assistant and MCP server during the run.

Every unit test gets its own ``hass``, and many build their own server. These
kept finished ones alive for the rest of a worker's run, so its memory grew
with every test:

- aiohttp memoizes each middleware chain it builds in a process-wide
  ``lru_cache`` of 1,024 entries keyed on the handler and its apps
  (``aiohttp.web_app._cached_build_middleware``). A request to one of Core's
  routes leaves an entry that holds the test's whole ``hass``.
- Core's test plugin replaces two functions that Core calls with ``hass`` by
  a mock for the whole session (``mock_zeroconf_resolver`` and
  ``mock_network``): ``aiohttp_client._async_make_resolver``, called for each
  HTTP client session, and ``network.async_get_loaded_adapters``. A mock
  records every call, so each caller's ``hass`` stays in its call list.
- FastMCP and its dependency injection (``uncalled_for``) cache what they
  compute from each tool function, keyed on the function: four
  ``lru_cache``\\ s of 5,000 entries and five dicts that never drop an entry.
  A tool function is a closure or a bound method of its server, so each
  entry keeps a whole server. The component clears the dicts for the same
  reason when it purges the server's modules (``purged_modules.py``).
- Core's test plugin runs ``gc.collect()`` and then ``gc.freeze()`` at the
  start of each module. Core's one-slot caches (the registry getters, the
  requirements manager) still hold the previous test's instance at that
  point, so it is frozen, and a frozen object is never collected.
  ``garbage_collection`` replaces that fixture with the collection alone.

Most of these caches have no public names, so this module reaches the private
ones. It lives outside the unit and app trees, whose checks refuse private
access to keep tests from forcing states Core never produces: dropping a cache
entry or a mock's call record changes no state a test observes.
"""

from __future__ import annotations

import gc
import sys
from collections.abc import Generator
from unittest.mock import Mock

import pytest
from aiohttp import web_app
from homeassistant.components import network
from homeassistant.helpers import aiohttp_client
from uncalled_for import annotations as injected_annotations
from uncalled_for import introspection, references

_FUNCTION_CACHES = (
    injected_annotations._metadata_cache,
    injected_annotations._annotation_cache,
    introspection._signature_cache,
    introspection._parameter_cache,
    references._reference_cache,
)

# Importing ``ha_mcp`` creates its data directory, and this module loads before
# the unit conftest points ``HA_MCP_CONFIG_DIR`` at a temporary one. A cache
# whose module no test imported holds nothing, so it is looked up, not imported.
_VENDORED_CACHES = {
    "ha_mcp._vendor.fastmcp.server.dependencies": "without_injected_parameters",
    "ha_mcp._vendor.fastmcp.server.sessions": "session_id_parameter_names",
    "ha_mcp._vendor.fastmcp.tools.function_tool": "_wrap_body_errors",
    "ha_mcp._vendor.fastmcp.utilities.types": "get_cached_typeadapter",
}


def _forget_calls(function: object) -> None:
    if isinstance(function, Mock):
        function.reset_mock()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None]:
    """Drop the references after the test's fixtures, ``hass`` included, are torn down."""
    try:
        return (yield)
    finally:
        web_app._cached_build_middleware.cache_clear()
        _forget_calls(aiohttp_client._async_make_resolver)
        _forget_calls(network.async_get_loaded_adapters)
        for module_name, cache_name in _VENDORED_CACHES.items():
            module = sys.modules.get(module_name)
            if module is not None:
                getattr(module, cache_name).cache_clear()
        for cache in _FUNCTION_CACHES:
            cache.clear()


@pytest.fixture(autouse=True, scope="module")
def garbage_collection() -> None:
    """Collect at the start of each module, as Core's fixture does, without freezing."""
    gc.collect()
