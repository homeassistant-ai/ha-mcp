"""Fixtures shared by the MCP server tests."""

from __future__ import annotations

import pytest

from ha_mcp.server import HomeAssistantSmartMCPServer


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> HomeAssistantSmartMCPServer:
    """The whole server, with no Home Assistant behind it."""
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    return HomeAssistantSmartMCPServer()
