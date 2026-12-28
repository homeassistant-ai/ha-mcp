"""HTTP client for the policy schema and value-source handlers."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from ha_mcp.policy.approval_queue import ApprovalQueue
from ha_mcp.policy.handlers import build_policy_handlers
from ha_mcp.policy.value_sources import clear_value_source_cache

SCHEMA = "/api/policy/tool-schema"


VALUES = "/api/policy/value-source"


@pytest.fixture(autouse=True)
def _fresh_value_cache() -> Iterator[None]:
    """Fetched values are cached for 30s per process; each test reads its own Core."""
    clear_value_source_cache()
    yield
    clear_value_source_cache()


async def _app(
    tmp_path: Path, server: object | None
) -> AsyncIterator[httpx.AsyncClient]:
    h = build_policy_handlers(data_dir=tmp_path, queue=ApprovalQueue(), server=server)
    app = Starlette(
        routes=[
            Route(SCHEMA, h["policy_get_tool_schema"], methods=["GET"]),
            Route(VALUES, h["policy_get_value_source"], methods=["GET"]),
        ]
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://settings"
    ) as client:
        yield client
