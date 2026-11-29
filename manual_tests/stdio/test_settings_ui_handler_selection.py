"""Manual Local stdio diagnostics."""

from __future__ import annotations

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.settings_ui import build_settings_handlers
from tests.src.unit.test_settings_ui_handler_selection import _ROUTES, _server
from tests.src.unit.test_settings_ui_handler_selection import (
    _own_data_dir as _own_data_dir,
)


async def _answer(
    server,
    route_name: str,
) -> httpx.Response:
    handlers = build_settings_handlers(server, is_sidecar=True)
    method, body = _ROUTES[route_name]
    app = Starlette(routes=[Route("/r", handlers[route_name], methods=[method])])
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://s") as client:
        return await client.request(method, "/r", json=body)


@pytest.mark.parametrize(
    "route_name", ["policy_get_pending", "policy_post_approve", "policy_post_deny"]
)
async def test_sidecar_refuses_approval_routes(
    route_name: str, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _server("live", monkeypatch, core_client)
    assert server is not None and server.approval_queue is not None
    response = await _answer(server, route_name)
    assert response.status_code == 503


async def test_sidecar_can_read_decision_pin_status(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    response = await _answer(
        _server("live", monkeypatch, core_client), "policy_get_decision_pin"
    )
    assert response.status_code == 200
    assert response.json() == {"set": False}
