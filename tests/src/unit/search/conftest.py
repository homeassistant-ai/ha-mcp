"""One frontend build for the search tests of a worker: a text search runs the
installed frontend's own code, and indexing it for every test takes seconds."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from custom_components.ha_mcp_tools import card_runtime, runtime_holders
from custom_components.ha_mcp_tools.overview_insights import InsightRules
from custom_components.ha_mcp_tools.page_host import kept_page

from .._card_definitions_core import cd, real_definitions


@pytest.fixture(scope="session")
def search_definitions() -> cd.CardDefinitions:
    """Made before the test starts, with its search page and the overview's
    rules, so their engines' threads outlive the test."""
    definitions = real_definitions()
    definitions.search.use(time.monotonic() + 60, lambda _page: None)
    kept_page(definitions, InsightRules).use(time.monotonic() + 60, lambda _page: None)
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
