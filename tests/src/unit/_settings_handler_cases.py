"""Shared setup for testing settings route handlers."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.routing import Route

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.settings_ui import build_settings_handlers

from ._real_server import build_server

POLICY_ROUTES = {
    "policy_get_pending": ("GET", None),
    "policy_post_approve": ("POST", {"token": "nope"}),
    "policy_post_deny": ("POST", {"token": "nope"}),
    "policy_get_decision_pin": ("GET", None),
}


@pytest.fixture(autouse=True)
def _own_data_dir(tmp_path, monkeypatch):
    """Each case keeps its policy and PIN files in its own data dir."""
    from ha_mcp.utils.data_paths import get_data_dir

    monkeypatch.setenv("HA_MCP_CONFIG_DIR", str(tmp_path))
    get_data_dir.cache_clear()
    yield
    get_data_dir.cache_clear()


def _server(
    setup: str, monkeypatch: pytest.MonkeyPatch, core_client: HomeAssistantClient
) -> HomeAssistantSmartMCPServer | None:
    if setup == "no_server":
        return None
    policies = "false" if setup == "no_queue" else "true"
    monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", policies)
    return build_server(monkeypatch, core_client)


def _app(key: str, path: str, *methods: str, **kwargs: Any) -> Starlette:
    handlers = build_settings_handlers(server=kwargs.pop("server", None), **kwargs)
    return Starlette(routes=[Route(path, handlers[key], methods=list(methods))])


def _recording_lock(events: list[str]) -> Any:
    @contextlib.contextmanager
    def lock(data_dir: Path | None = None) -> Iterator[None]:
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    return lock
