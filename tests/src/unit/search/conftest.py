"""One frontend build for the search tests of a worker: a text search runs the
installed frontend's own code, and indexing it for every test takes seconds."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from .._card_definitions_core import cd, real_definitions


@pytest.fixture(scope="session")
def search_definitions() -> cd.CardDefinitions:
    """Made before the test starts, with its search page, so their engines'
    threads outlive the test."""
    definitions = real_definitions()
    definitions.search.use(time.monotonic() + 60, lambda _page: None)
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
