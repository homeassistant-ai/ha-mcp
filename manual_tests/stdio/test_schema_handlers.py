"""Manual Local stdio diagnostics."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from tests.src.unit.policy.test_schema_handlers import SCHEMA as SCHEMA
from tests.src.unit.policy.test_schema_handlers import VALUES as VALUES
from tests.src.unit.policy.test_schema_handlers import _app as _app
from tests.src.unit.policy.test_schema_handlers import (
    _fresh_value_cache as _fresh_value_cache,
)


@pytest.fixture
async def sidecar_api(tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The settings sidecar builds the handlers with no server to introspect."""
    async for client in _app(tmp_path, None):
        yield client


async def test_tool_schema_in_the_sidecar_says_it_is_unavailable(
    sidecar_api: httpx.AsyncClient,
) -> None:
    r = await sidecar_api.get(f"{SCHEMA}?name=ha_call_service")
    assert r.status_code == 503


async def test_value_source_in_the_sidecar_says_it_is_unavailable(
    sidecar_api: httpx.AsyncClient,
) -> None:
    r = await sidecar_api.get(f"{VALUES}?source=ha_domains")
    assert r.status_code == 503
