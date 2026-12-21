"""Instance identifier prefixes exposed tool names without changing the default catalog."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.setup import async_setup_component
from pydantic import ValidationError

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import Settings, get_global_settings, reset_global_settings
from ha_mcp.instance_identifier import canonical_tool_name, expose_tool_name
from ha_mcp.llm_exposure import META_EXPOSED_KEY, META_NAMESPACE, META_PINNED_KEY
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.server_instructions import compose_instructions
from ha_mcp.settings_ui import save_tool_config
from ha_mcp.tools.instance_identifier_middleware import InstanceIdentifierMiddleware
from ha_mcp.tools.renamed_tool_middleware import RenamedToolAliasMiddleware

from .._core_setup import set_up_tools_entry
from .._real_server import build_server

_OWNER_TEXT = (
    "Notes live in input_text.ha_notes. "
    "Guest mode is input_boolean.ha_guest_mode. "
    "Restart the script with script.ha_restart."
)


def _server(
    monkeypatch: pytest.MonkeyPatch, digit: str | None
) -> HomeAssistantSmartMCPServer:
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "unused")
    if digit is None:
        monkeypatch.delenv("HAMCP_INSTANCE_IDENTIFIER", raising=False)
    else:
        monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", digit)
    reset_global_settings()
    return HomeAssistantSmartMCPServer()


def test_unset_identifier_leaves_canonical_names() -> None:
    reset_global_settings()
    get_global_settings().instance_identifier = ""
    assert expose_tool_name("ha_get_overview") == "ha_get_overview"
    assert canonical_tool_name("ha_get_overview") == "ha_get_overview"


def test_digit_maps_tool_names_and_leaves_other_names() -> None:
    get_global_settings().instance_identifier = "0"
    assert expose_tool_name("ha_get_overview") == "ha0_get_overview"
    assert canonical_tool_name("ha0_get_overview") == "ha_get_overview"
    assert canonical_tool_name("ha_get_overview") == "ha_get_overview"
    assert expose_tool_name("skill") == "skill"
    get_global_settings().instance_identifier = ""


@pytest.mark.parametrize("value", ["", "0", "9", " 3 "])
def test_valid_identifier_values_are_accepted(value: str) -> None:
    settings = Settings(
        _env_file=None,
        HOMEASSISTANT_URL="http://127.0.0.1:9",
        HOMEASSISTANT_TOKEN="unused",
        HAMCP_INSTANCE_IDENTIFIER=value,
    )
    assert settings.instance_identifier == value.strip()


@pytest.mark.parametrize("value", ["10", "a", "00", "-1", "1.0", "ha0"])
def test_invalid_identifier_values_are_rejected(value: str) -> None:
    with pytest.raises(ValidationError, match="single digit"):
        Settings(
            _env_file=None,
            HOMEASSISTANT_URL="http://127.0.0.1:9",
            HOMEASSISTANT_TOKEN="unused",
            HAMCP_INSTANCE_IDENTIFIER=value,
        )


async def test_default_catalog_keeps_ha_tool_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch, None)
    async with Client(server.mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
    assert "ha_get_overview" in names
    assert "ha0_get_overview" not in names
    assert all(name.startswith("ha_") for name in names)


async def test_configured_digit_prefixes_listed_tool_names_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plain = _server(monkeypatch, None)
    async with Client(plain.mcp) as client:
        canonical = {tool.name: tool for tool in await client.list_tools()}
    server = _server(monkeypatch, "4")
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        resources = await client.list_resources()
    names = {tool.name for tool in tools}
    assert "ha4_get_overview" in names
    assert "ha_get_overview" not in names
    assert all(name.startswith("ha4_") for name in names)
    search = next(tool for tool in tools if tool.name == "ha4_search")
    assert search.description == canonical["ha_search"].description
    assert search.title == canonical["ha_search"].title
    assert resources
    assert all(str(resource.uri).startswith("skill://") for resource in resources)
    assert all("/4/" not in str(resource.uri) for resource in resources)


def _payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    text = result.content[0].text
    parsed = json.loads(text)
    assert isinstance(parsed, dict)
    return parsed


def _state(result: Any) -> dict[str, Any]:
    record = _payload(result)["data"]
    assert isinstance(record, dict)
    return record


async def test_prefixed_and_canonical_calls_reach_the_same_tool(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.ha_uptime", "42")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "2")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        prefixed = await client.call_tool(
            "ha2_get_state", {"entity_id": "sensor.ha_uptime"}
        )
        canonical = await client.call_tool(
            "ha_get_state", {"entity_id": "sensor.ha_uptime"}
        )
    assert _state(prefixed)["state"] == "42"
    assert _state(canonical)["state"] == "42"
    assert _state(prefixed)["entity_id"] == "sensor.ha_uptime"
    assert "ha2_uptime" not in json.dumps(_payload(prefixed))


async def test_skill_guide_and_overview_keep_canonical_tool_names(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.ha_uptime", "7")
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "6")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        guide = await client.call_tool("ha6_get_skill_guide", {})
        overview = await client.call_tool("ha6_get_overview", {})
        state = await client.call_tool(
            "ha6_get_state", {"entity_id": "sensor.ha_uptime"}
        )
    guide_payload = _payload(guide)
    assert "ha_get_skill_guide" in guide_payload["how_to_use"]
    assert "ha6_get_skill_guide" not in guide_payload["how_to_use"]
    overview_payload = _payload(overview)
    discovery = json.dumps(overview_payload["tool_discovery"])
    assert "ha_search_tools" in discovery
    assert "ha6_search_tools" not in discovery
    assert _state(state)["entity_id"] == "sensor.ha_uptime"


async def test_skill_guide_error_keeps_the_submitted_file_name(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_get_skill_guide",
            {"file": "ha_get_state"},
            raise_on_error=False,
        )
    assert result.is_error
    body = json.loads(result.content[0].text)
    assert body["file"] == "ha_get_state"
    assert "ha_get_state" in body["error"]["message"]
    assert "ha7_get_state" not in json.dumps(body)


async def test_instance_middleware_runs_before_the_rename_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch, "1")
    chain = server.mcp.middleware
    instance = [
        i for i, mw in enumerate(chain) if isinstance(mw, InstanceIdentifierMiddleware)
    ]
    alias = [
        i for i, mw in enumerate(chain) if isinstance(mw, RenamedToolAliasMiddleware)
    ]
    assert instance, "the instance identifier middleware is not registered"
    assert alias, "the rename alias is not registered"
    assert instance[0] < alias[0]


async def test_llm_exposure_uses_canonical_names_when_prefixed(
    core_client: HomeAssistantClient,
    embedded: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "4")
    assert save_tool_config({"llm_api": {"ha_get_state": False}})
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    restart = tools["ha4_restart"].meta[META_NAMESPACE]
    hidden = tools["ha4_get_state"].meta[META_NAMESPACE]
    pinned = tools["ha4_get_overview"].meta[META_NAMESPACE]
    assert restart[META_EXPOSED_KEY] is False
    assert hidden[META_EXPOSED_KEY] is False
    assert pinned[META_PINNED_KEY] is True


async def test_prefixed_proxy_keeps_an_area_name(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert await async_setup_component(hass, "config", {})
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_call_write_tool",
            {
                "name": "ha7_set_area_or_floor",
                "arguments": {"kind": "area", "name": "ha7_kitchen"},
            },
        )
    assert _payload(result)["success"] is True
    assert ar.async_get(hass).async_get_area_by_name("ha7_kitchen") is not None
    assert ar.async_get(hass).async_get_area_by_name("ha_kitchen") is None


async def test_started_server_keeps_its_prefix_after_settings_reset(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.ha_uptime", "3")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "3")
    reset_global_settings()
    get_global_settings().instance_identifier = "3"
    async with Client(server.mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        result = await client.call_tool(
            "ha7_get_state", {"entity_id": "sensor.ha_uptime"}
        )
        rejected = await client.call_tool(
            "ha3_get_state",
            {"entity_id": "sensor.ha_uptime"},
            raise_on_error=False,
        )
    assert "ha7_get_state" in names
    assert "ha3_get_state" not in names
    assert _state(result)["state"] == "3"
    assert "ha_report_issue" in (server.mcp.instructions or "")
    assert "ha7_report_issue" not in (server.mcp.instructions or "")
    assert rejected.is_error


async def test_custom_instructions_keep_entity_ids_when_an_identifier_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    reset_global_settings()
    settings = get_global_settings()
    settings.custom_instructions = _OWNER_TEXT
    settings.read_only_mode = False
    text = compose_instructions(None, settings, tool_search=True)
    assert _OWNER_TEXT in text
    assert "input_text.ha7_notes" not in text
    assert "input_boolean.ha7_guest_mode" not in text
    assert "script.ha7_restart" not in text


async def test_a_missing_script_error_keeps_the_core_entity_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, core_client)
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha7_get_state",
            {"entity_id": "script.ha_restart"},
            raise_on_error=False,
        )
    assert result.is_error
    body = json.dumps(_payload(result))
    assert "script.ha_restart" in body
    assert "script.ha7_restart" not in body


async def test_file_payload_keeps_home_assistant_text(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    yaml_text = (
        "sensor:\n  - platform: ha_uptime\nlight:\n  - entity_id: light.ha_kitchen\n"
    )
    path = Path(hass.config.path("configuration.yaml"))
    await hass.async_add_executor_job(
        lambda: path.write_text(yaml_text, encoding="utf-8")
    )
    await set_up_tools_entry(hass)
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("HAMCP_ENABLE_FILESYSTEM_TOOLS", "true")
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    server = build_server(monkeypatch, component_core_client)
    async with Client(server.mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "ha7_read_file" in names
        result = await client.call_tool("ha7_read_file", {"path": "configuration.yaml"})
    payload = json.dumps(_payload(result))
    assert "sensor.ha_uptime" in payload or "platform: ha_uptime" in payload
    assert "light.ha_kitchen" in payload
    assert "ha7_uptime" not in payload
    assert "ha7_kitchen" not in payload


def test_instructions_keep_the_canonical_skill_tool_name() -> None:
    settings = get_global_settings()
    settings.instance_identifier = "5"
    settings.custom_instructions = ""
    settings.read_only_mode = False
    text = compose_instructions(None, settings, tool_search=True)
    assert "ha_report_issue" in text
    assert "ha5_report_issue" not in text
    settings.instance_identifier = ""
