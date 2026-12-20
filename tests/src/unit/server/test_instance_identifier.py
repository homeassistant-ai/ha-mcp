"""Instance identifier prefixes exposed tool names without changing the default catalog."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.config import Settings, get_global_settings, reset_global_settings
from ha_mcp.instance_identifier import (
    canonical_tool_name,
    expose_tool_name,
    rewrite_tool_names,
)
from ha_mcp.server import HomeAssistantSmartMCPServer
from ha_mcp.server_instructions import compose_instructions
from ha_mcp.tools.instance_identifier_middleware import InstanceIdentifierMiddleware
from ha_mcp.tools.renamed_tool_middleware import RenamedToolAliasMiddleware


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
    assert rewrite_tool_names("Call ha_search then ha_get_skill_guide.") == (
        "Call ha_search then ha_get_skill_guide."
    )


def test_digit_rewrites_tool_names_and_leaves_non_tools() -> None:
    get_global_settings().instance_identifier = "0"
    assert expose_tool_name("ha_get_overview") == "ha0_get_overview"
    assert canonical_tool_name("ha0_get_overview") == "ha_get_overview"
    assert canonical_tool_name("ha_get_overview") == "ha_get_overview"
    rewritten = rewrite_tool_names(
        "Call ha_search. Ignore ha_mcp and ha_error_code and ha_token."
    )
    assert rewritten == "Call ha0_search. Ignore ha_mcp and ha_error_code and ha_token."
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


async def test_configured_digit_prefixes_listed_tools_and_descriptions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch, "4")
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    names = {tool.name for tool in tools}
    assert "ha4_get_overview" in names
    assert "ha_get_overview" not in names
    assert all(name.startswith("ha4_") for name in names)
    search = next(tool for tool in tools if tool.name == "ha4_search")
    assert search.description is not None
    # Cross-tool mentions in descriptions must use the exposed names.
    joined = " ".join(tool.description or "" for tool in tools)
    assert "ha4_get_skill_guide" in joined or "ha_get_skill_guide" not in joined


async def test_prefixed_and_canonical_calls_reach_the_same_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = _server(monkeypatch, "2")
    async with Client(server.mcp) as client:
        prefixed = await client.call_tool("ha2_get_overview", {}, raise_on_error=False)
        canonical = await client.call_tool("ha_get_overview", {}, raise_on_error=False)
    assert "Unknown tool" not in str(prefixed)
    assert "Unknown tool" not in str(canonical)


async def test_search_proxies_accept_prefixed_inner_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    server = _server(monkeypatch, "7")
    async with Client(server.mcp) as client:
        names = {tool.name for tool in await client.list_tools()}
        assert "ha7_search_tools" in names
        assert "ha7_call_read_tool" in names
        assert "ha_search_tools" not in names
        found = await client.call_tool(
            "ha7_search_tools",
            {"tools": ["ha7_get_overview"]},
            raise_on_error=False,
        )
        dispatched = await client.call_tool(
            "ha7_call_read_tool",
            {"name": "ha7_get_overview", "arguments": {}},
            raise_on_error=False,
        )
    payload = str(found)
    assert "ha7_get_overview" in payload
    assert "Unknown tool" not in str(dispatched)


async def test_skill_guide_and_overview_hints_use_exposed_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "true")
    server = _server(monkeypatch, "6")
    async with Client(server.mcp) as client:
        guide = await client.call_tool("ha6_get_skill_guide", {}, raise_on_error=False)
        overview = await client.call_tool("ha6_get_overview", {}, raise_on_error=False)
        retired = await client.call_tool("ha6_get_addon", {}, raise_on_error=False)
    guide_text = str(guide)
    assert "ha6_get_skill_guide" in guide_text
    assert "ha_get_skill_guide" not in guide_text
    overview_text = str(overview)
    assert "ha_search_tools" not in overview_text
    assert "ha_call_read_tool" not in overview_text
    assert "Unknown tool" not in str(retired)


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


def test_instructions_use_the_exposed_skill_tool_name() -> None:
    settings = get_global_settings()
    settings.instance_identifier = "5"
    settings.custom_instructions = ""
    settings.read_only_mode = False
    text = compose_instructions(None, settings, tool_search=True)
    assert "ha5_report_issue" in text
    assert "ha_report_issue" not in text
    settings.instance_identifier = ""
