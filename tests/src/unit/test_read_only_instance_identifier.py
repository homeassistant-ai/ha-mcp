"""Read Only Mode blocks a write named with the instance prefix."""

from __future__ import annotations

import json

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient

from ._real_server import build_server


async def test_a_prefixed_write_is_blocked_in_read_only_mode(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Read Only Mode keys on ``ha_*``. A prefixed call that skipped the
    instance map would look unknown and run."""
    hass.states.async_set("light.readonly_prefix", "off")
    monkeypatch.setenv("READ_ONLY_MODE", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.readonly_prefix",
            },
            raise_on_error=False,
        )
    assert result.is_error
    body = json.loads(result.content[0].text)
    assert body["error"]["code"] == "READ_ONLY_MODE"
    state = hass.states.get("light.readonly_prefix")
    assert state is not None
    assert state.state == "off"


async def test_a_prefixed_proxied_write_is_blocked_in_read_only_mode(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The proxy envelope carries the exposed inner name. Read Only Mode
    has to see the canonical inner name."""
    hass.states.async_set("light.readonly_proxy", "off")
    monkeypatch.setenv("READ_ONLY_MODE", "true")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_call_write_tool",
            {
                "name": "ha7_call_service",
                "arguments": {
                    "domain": "light",
                    "service": "turn_on",
                    "entity_id": "light.readonly_proxy",
                },
            },
            raise_on_error=False,
        )
    assert result.is_error
    body = json.loads(result.content[0].text)
    assert body["error"]["code"] == "READ_ONLY_MODE"
    state = hass.states.get("light.readonly_proxy")
    assert state is not None
    assert state.state == "off"
