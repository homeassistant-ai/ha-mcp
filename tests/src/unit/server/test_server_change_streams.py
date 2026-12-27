"""A Home Assistant restart must not end the client's session (#3538).

A client offered change notifications under MCP 2026-07-28 holds a
``subscriptions/listen`` stream open. ha-mcp never publishes to it, so all the
stream does is drop when Home Assistant restarts. Claude Code then spends its
reconnect attempts before the server is back and stays disconnected.
"""

from __future__ import annotations

import pytest

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.server import HomeAssistantSmartMCPServer


async def test_clients_are_not_invited_to_hold_a_stream_that_stays_silent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    server = HomeAssistantSmartMCPServer()

    # A pinned protocol version would skip the capability exchange.
    async with Client(server.mcp) as client:
        assert client.protocol_version == "2026-07-28"
        offered = client.server_capabilities

    assert offered is not None
    assert offered.tools is not None
    assert offered.prompts is not None
    assert offered.resources is not None
    assert not offered.tools.list_changed
    assert not offered.prompts.list_changed
    assert not offered.resources.list_changed
    assert not offered.resources.subscribe
