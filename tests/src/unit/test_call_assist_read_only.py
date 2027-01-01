"""What Read Only Mode leaves of ``ha_call_assist`` on a whole server: called
directly and through the search proxies, with the setting on or on the
``/readonly`` endpoint."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import nullcontext
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.read_only import read_only_request
from ha_mcp.server import HomeAssistantSmartMCPServer as Server

from ._llm_api_helpers import set_up_made_up_api
from ._real_server import build_server
from ._switched_states import Devices, set_up_assist, set_up_exposed

LIGHT = {"tool": "intent__HassTurnOn", "data": {"name": "light.a"}}


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    await set_up_assist(hass)
    await set_up_made_up_api(hass)
    return await set_up_exposed(hass, {"light.a": "off"})


@pytest.fixture(params=["setting", "endpoint"])
def read_only_server(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    component_core_client: HomeAssistantClient,
    devices: Devices,
) -> Iterator[Server]:
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    by_setting = request.param == "setting"
    monkeypatch.setenv("READ_ONLY_MODE", str(by_setting).lower())
    server = build_server(monkeypatch, component_core_client)
    with nullcontext() if by_setting else read_only_request():
        yield server


async def _call(server: Server, route: str, arguments: dict[str, Any]) -> Any:
    name = "ha_call_assist"
    if route != "direct":
        name, arguments = route, {"name": name, "arguments": arguments}
    async with Client(server.mcp) as client:
        return await client.call_tool(name, arguments, raise_on_error=False)


@pytest.mark.parametrize("route", ["direct", "ha_call_read_tool"])
async def test_the_llm_apis_can_be_listed_described_and_read(
    read_only_server: Server, route: str
) -> None:
    api = {"llm_api": "made_up"}
    for arguments in ({}, api, api | {"tool": "sort"}):
        result = await _call(read_only_server, route, arguments)
        assert not result.is_error, result

    read = await _call(read_only_server, route, api | {"tool": "count", "data": {}})
    written = await _call(read_only_server, route, api | {"tool": "sort", "data": {}})

    assert not read.is_error, read
    assert written.is_error
    assert "READ_ONLY_MODE" in str(written)


@pytest.mark.parametrize("route", ["direct", "ha_call_read_tool", "ha_call_write_tool"])
async def test_no_route_controls_a_device(
    read_only_server: Server, devices: Devices, route: str
) -> None:
    result = await _call(read_only_server, route, LIGHT)

    error = json.loads(result.content[0].text)
    assert error["error"]["code"] == "READ_ONLY_MODE"
    assert "llm_api" in error["error"]["message"]
    assert devices.calls == []


@pytest.mark.usefixtures("devices")
async def test_the_read_proxy_runs_no_writing_llm_tool_with_the_mode_off(
    monkeypatch: pytest.MonkeyPatch, component_core_client: HomeAssistantClient
) -> None:
    """Clients approve the read proxy by itself, as its annotation says it only
    reads; whether an LLM API tool does is known in the call alone."""
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("ENABLE_STRICT_MANDATORY_BPS", "false")
    server = build_server(monkeypatch, component_core_client)
    sort = {"llm_api": "made_up", "tool": "sort", "data": {}}

    read = await _call(server, "ha_call_read_tool", sort | {"tool": "count"})
    written = await _call(server, "ha_call_read_tool", sort)
    by_write_proxy = await _call(server, "ha_call_write_tool", sort)

    assert not read.is_error, read
    assert written.is_error, written
    assert "Use ha_call_write_tool" in str(written)
    assert not by_write_proxy.is_error, by_write_proxy
