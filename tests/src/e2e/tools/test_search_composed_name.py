"""
E2E: ha_search finds an entity by the name Home Assistant shows for it, and by an alias.

Since Home Assistant 2026.11 that name is composed by Core from the parent
device, device and entity names, and the friendly_name state attribute is the
legacy name (#2965). The test container's kitchen_sink power strip has outlets
as child devices, whose sensors carry a composed name that differs from their
friendly_name on a fresh install.
"""

import logging
import uuid

import pytest

from ..utilities.assertions import MCPAssertions, assert_mcp_success
from ..utilities.topology import component_surface_available

logger = logging.getLogger(__name__)


@pytest.mark.asyncio
@pytest.mark.requires_component_surface
async def test_search_finds_an_entity_by_the_name_home_assistant_shows(mcp_client):
    async with MCPAssertions(mcp_client) as mcp:
        listed = await mcp.call_tool_success(
            "ha_search",
            {
                "domain_filter": "sensor",
                "limit": 200,
                "result_fields": ["entity_id", "name", "friendly_name"],
            },
        )
        differing = [
            row for row in listed["entities"] if row["name"] != row["friendly_name"]
        ]
        assert differing, (
            "no sensor in the test container has a composed name that differs "
            "from its friendly_name"
        )
        target = differing[0]

        found = await mcp.call_tool_success("ha_search", {"query": target["name"]})

        assert target["entity_id"] in [row["entity_id"] for row in found["entities"]]


@pytest.fixture
async def helper_with_alias(mcp_client):
    """Create an input_boolean helper, then set an alias on it via
    ``ha_set_entity``. Its name shares no word with the alias, so that only the
    alias can match the query."""
    alias = f"e2e1170alias{uuid.uuid4().hex[:8]}"
    helper_res = await mcp_client.call_tool(
        "ha_config_set_helper",
        {
            "helper_type": "input_boolean",
            "name": f"Probe toggle {uuid.uuid4().hex[:8]}",
        },
    )
    helper_data = assert_mcp_success(helper_res, "Create alias-target helper")
    eid = helper_data.get("entity_id") or f"input_boolean.{helper_data['data']['id']}"
    await mcp_client.call_tool("ha_set_entity", {"entity_id": eid, "aliases": [alias]})
    yield {"entity_id": eid, "alias": alias}
    try:
        await mcp_client.call_tool(
            "ha_remove_helpers_integrations",
            {"target": eid, "helper_type": "input_boolean", "confirm": True},
        )
    except Exception as exc:  # pragma: no cover  # noqa: BLE001
        logger.warning(f"Cleanup of {eid} failed: {exc}")


@pytest.mark.asyncio
async def test_search_finds_entity_by_alias_issue_1170(mcp_client, helper_with_alias):
    """Entity registry aliases are honoured, and without the component labelled
    ``alias_match``. (#1170 finding 8 — closes #1166.)"""
    fixture = helper_with_alias
    res = await mcp_client.call_tool(
        "ha_search",
        {"query": fixture["alias"], "exact_match": False, "limit": 5},
    )
    data = assert_mcp_success(res, "search by alias")
    entity_ids = [r["entity_id"] for r in data["entities"]]
    assert fixture["entity_id"] in entity_ids, (
        f"alias query did not surface target entity: {data}"
    )
    target = next(r for r in data["entities"] if r["entity_id"] == fixture["entity_id"])
    if not component_surface_available():
        assert target["match_type"] == "alias_match", target
