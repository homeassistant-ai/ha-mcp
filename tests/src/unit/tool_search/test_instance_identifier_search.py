"""Tool search and the call proxies speak the exposed ``ha<digit>_*`` names."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient

from .._real_server import build_server


def _payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    parsed = json.loads(result.content[0].text)
    assert isinstance(parsed, dict)
    return parsed


def _state(result: Any) -> dict[str, Any]:
    record = _payload(result)["data"]
    assert isinstance(record, dict)
    return record


async def test_search_proxies_accept_prefixed_inner_names(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("light.ha_kitchen", "on")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "ha7_search_tools" in names
        assert "ha7_call_read_tool" in names
        assert "ha_search_tools" not in names
        dispatched = await client.call_tool(
            "ha7_call_read_tool",
            {"name": "ha7_get_state", "arguments": {"entity_id": "light.ha_kitchen"}},
        )
    assert _state(dispatched)["state"] == "on"
    assert _state(dispatched)["entity_id"] == "light.ha_kitchen"


async def test_search_results_use_the_exposed_tool_names(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A client calls the name search returns. An unprefixed hit would miss."""
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        found = await client.call_tool("ha7_search_tools", {"query": "entity state"})
        named = await client.call_tool("ha7_search_tools", {"tools": ["ha7_get_state"]})
    hits = list(found.data)
    named_hits = list(named.data)
    assert hits
    assert all(str(hit["name"]).startswith("ha7_") for hit in hits)
    assert any(hit["name"] == "ha7_get_state" for hit in hits)
    assert named_hits[0]["name"] == "ha7_get_state"
    assert all(hit["name"] != "ha_get_state" for hit in named_hits)


async def test_a_prefixed_retired_proxy_call_warns_that_the_tool_list_is_stale(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The warning is the only signal that a served retired name is stale."""
    for domain in ("config", "homeassistant"):
        assert await async_setup_component(hass, domain, {})
    er.async_get(hass).async_get_or_create(
        "light", "demo", "lamp", suggested_object_id="lamp"
    )
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        retired = await client.call_tool(
            "ha7_call_read_tool",
            {
                "name": "ha7_get_entity_exposure",
                "arguments": {"assistant": "conversation"},
            },
        )
        current = await client.call_tool(
            "ha7_call_read_tool",
            {
                "name": "ha7_get_entity",
                "arguments": {"entity_id": "light.lamp"},
            },
        )
    retired_warnings = _payload(retired).get("warnings") or []
    assert any("stale copy" in warning for warning in retired_warnings)
    assert any("ha_get_entity_exposure" in warning for warning in retired_warnings)
    assert "warnings" not in _payload(current) or not any(
        "stale copy" in warning for warning in _payload(current).get("warnings") or []
    )


async def test_double_wrapped_prefixed_json_arguments_are_not_a_rename(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.ha_uptime", "9")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_call_read_tool",
            {
                "name": "ha7_call_read_tool",
                "arguments": json.dumps(
                    {
                        "name": "ha7_get_state",
                        "arguments": {"entity_id": "sensor.ha_uptime"},
                    }
                ),
            },
        )
    assert _state(result)["state"] == "9"
    assert "stale copy" not in json.dumps(_payload(result))


def _nested_json_past_decoder_limit() -> str:
    """Return balanced JSON deep enough for ``json.loads`` to overflow."""
    depth = 1_000
    while depth <= 4_000_000:
        text = "[" * depth + "0" + "]" * depth
        try:
            json.loads(text)
        except RecursionError:
            return text
        depth *= 2
    raise AssertionError("json.loads accepted nesting past 4,000,000 levels")


async def test_deeply_nested_json_arguments_keep_structured_validation(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested = _nested_json_past_decoder_limit()
    hass.states.async_set("sensor.ha_uptime", "11")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_call_read_tool",
            {"name": "ha7_call_read_tool", "arguments": nested},
            raise_on_error=False,
        )
        parsed = await client.call_tool(
            "ha7_call_read_tool",
            {
                "name": "ha7_get_state",
                "arguments": json.dumps({"entity_id": "sensor.ha_uptime"}),
            },
        )
    assert result.is_error
    body = json.loads(result.content[0].text)
    assert body["error"]["code"] == "VALIDATION_INVALID_JSON"
    assert _state(parsed)["state"] == "11"
