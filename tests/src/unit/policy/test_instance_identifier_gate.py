"""A prefixed call is gated only when the instance map runs before the policy gate."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.policy.model import Policy, Rule
from ha_mcp.policy.persistence import save_policy
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.utils.data_paths import get_data_dir

from .._real_server import build_server

_ENTITY = "light.instance_gate"


async def _held(
    server: HomeAssistantSmartMCPServer,
    client: Client,
    name: str,
    arguments: dict[str, object],
) -> None:
    call = asyncio.create_task(client.call_tool(name, arguments, raise_on_error=False))
    queue = server.approval_queue
    for _ in range(50):
        if queue.list_pending():
            break
        if call.done():
            break
        await asyncio.sleep(0.05)
    pending = queue.list_pending()
    assert pending, "the prefixed call ran instead of waiting for approval"
    queue.deny(pending[0].token)
    result = await call
    assert result.is_error


async def test_a_prefixed_call_is_held_by_the_policy_gate(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set(_ENTITY, "off")
    save_policy(
        get_data_dir(),
        Policy(wait_seconds=5, rules=[Rule(tool_name="ha_call_service")]),
    )
    monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        await _held(
            server,
            client,
            "ha7_call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": _ENTITY,
            },
        )
    state = hass.states.get(_ENTITY)
    assert state is not None
    assert state.state == "off"


async def test_a_prefixed_proxied_call_is_held_by_the_policy_gate(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set(_ENTITY, "off")
    save_policy(
        get_data_dir(),
        Policy(wait_seconds=5, rules=[Rule(tool_name="ha_call_service")]),
    )
    monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", "true")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        await _held(
            server,
            client,
            "ha7_call_write_tool",
            {
                "name": "ha7_call_service",
                "arguments": {
                    "domain": "light",
                    "service": "turn_on",
                    "entity_id": _ENTITY,
                },
            },
        )
    state = hass.states.get(_ENTITY)
    assert state is not None
    assert state.state == "off"
