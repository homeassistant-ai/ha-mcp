"""E2E: ``ha_manage_blueprints`` answers for every blueprint domain Core has,
with Core's own names and compatibility check (#2632). Where the component
does not answer, a save goes on unchecked, with a warning.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.topology import component_surface_available

# Home Assistant's template integration installs this blueprint on setup; the
# e2e configuration defines template entities, so it is there on every lane.
_BUNDLED_TEMPLATE = "homeassistant/inverted_binary_sensor.yaml"


@pytest.mark.component_topology
async def test_template_blueprints_are_listed_by_their_own_name(
    mcp_client: Any,
) -> None:
    async with MCPAssertions(mcp_client) as mcp:
        listing = await mcp.call_tool_success(
            "ha_manage_blueprints", {"action": "list", "domain": "template"}
        )
        got = await mcp.call_tool_success(
            "ha_manage_blueprints",
            {"action": "get", "domain": "template", "path": _BUNDLED_TEMPLATE},
        )

    rows = {row["path"]: row for row in listing["data"]["blueprints"]}
    name = got["data"]["metadata"]["name"]
    assert rows[_BUNDLED_TEMPLATE]["name"] == name, rows[_BUNDLED_TEMPLATE]
    assert name != "inverted_binary_sensor"
    # Nothing in the e2e configuration is built on it; without the component
    # Home Assistant's API (search/related) has no lookup for template
    # blueprints.
    if component_surface_available():
        assert got["data"]["used_by"] == [], got
    else:
        assert "used_by" not in got["data"], got
        assert any("ha_mcp_tools" in w for w in got["warnings"]), got


@pytest.mark.component_topology
async def test_a_save_is_checked_where_the_component_answers(mcp_client: Any) -> None:
    path = f"e2e/min_version_{uuid.uuid4().hex[:8]}.yaml"
    yaml_text = (
        "blueprint:\n"
        "  name: E2E min_version\n"
        "  domain: automation\n"
        "  homeassistant:\n"
        "    min_version: 9999.1.0\n"
        "triggers: []\n"
        "actions: []\n"
    )
    params = {"action": "save", "domain": "automation", "path": path, "yaml": yaml_text}
    try:
        async with MCPAssertions(mcp_client) as mcp:
            if component_surface_available():
                refused = await mcp.call_tool_failure(
                    "ha_manage_blueprints",
                    params,
                    expected_error="Requires at least Home Assistant 9999.1.0",
                )
                assert refused["error"]["code"] == "VALIDATION_FAILED", refused
            else:
                saved = await mcp.call_tool_success("ha_manage_blueprints", params)
                assert any("min_version" in w for w in saved["warnings"]), saved
    finally:
        # Removes the file an unchecked save left; a refused save left none.
        await safe_call_tool(
            mcp_client,
            "ha_manage_blueprints",
            {"action": "delete", "domain": "automation", "path": path, "confirm": True},
        )


@pytest.mark.component_topology
async def test_a_list_without_a_domain_reads_every_store_the_component_names(
    mcp_client: Any,
) -> None:
    async with MCPAssertions(mcp_client) as mcp:
        listing = await mcp.call_tool_success(
            "ha_manage_blueprints", {"action": "list"}
        )
        got = await mcp.call_tool_success(
            "ha_manage_blueprints",
            {"action": "get", "domain": "template", "path": _BUNDLED_TEMPLATE},
        )

    data = listing["data"]
    rows = {(row["domain"], row["path"]) for row in data["blueprints"]}
    if component_surface_available():
        assert ("template", _BUNDLED_TEMPLATE) in rows, data
        assert "warnings" not in listing, listing
        # The text is the blueprint Core loaded, which the metadata describes.
        assert got["data"]["yaml_source"] == "core", got
    else:
        assert data["domains"] == ["automation"], data
        assert any("ha_mcp_tools" in w for w in listing["warnings"]), listing
