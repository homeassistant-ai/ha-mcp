"""One frontend build for the search tests of a worker: a text search runs the
installed frontend's own code, and indexing it for every test takes seconds."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_mcp_tools import card_runtime, runtime_holders
from custom_components.ha_mcp_tools.page_host import shared_page
from custom_components.ha_mcp_tools.search_page import SearchPage

from .._card_definitions_core import cd, real_definitions


@pytest.fixture(scope="session")
def search_definitions() -> cd.CardDefinitions:
    """Made before the test starts, with its page, so that the engine's thread
    outlives the test."""
    definitions = real_definitions()
    shared_page(definitions).use(SearchPage, time.monotonic() + 60, lambda _page: None)
    # Each test has its own Core, and the first to stop, or to unload an entry,
    # would end these engines.
    card_runtime.live_threads.clear()
    runtime_holders.live_holders.clear()
    return definitions


@pytest.fixture(autouse=True)
def _shared_frontend_build(
    request: pytest.FixtureRequest,
    search_definitions: cd.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if "card_index" not in request.fixturenames:  # that test brings its own build
        monkeypatch.setattr(
            cd, "async_get_definitions", AsyncMock(return_value=search_definitions)
        )
