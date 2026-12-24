"""E2E: ``ha_call_service`` with an area as its target.

Core expands the area and applies the exclude itself, so only a real Home
Assistant shows that the block reaches it through the component whole.
"""

from uuid import uuid4

import pytest

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.wait_helpers import wait_for_entity_state

pytestmark = pytest.mark.requires_component_surface


@pytest.fixture
async def switches_in_an_area(mcp_client):
    """An area and three input_booleans in it, all off."""
    suffix = uuid4().hex[:8]
    created: list[str] = []
    area_id = None
    try:
        async with MCPAssertions(mcp_client) as mcp:
            area = await mcp.call_tool_success(
                "ha_set_area_or_floor", {"kind": "area", "name": f"Target {suffix}"}
            )
            area_id = area["area_id"]
            for number in range(3):
                helper = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        "helper_type": "input_boolean",
                        "name": f"Target {number} {suffix}",
                        "config": {"initial": False},
                    },
                )
                created.append(helper["entity_id"])
                await mcp.call_tool_success(
                    "ha_set_entity", {"entity_id": created[-1], "area_id": area_id}
                )
        for entity_id in created:
            assert await wait_for_entity_state(mcp_client, entity_id, "off")
        yield area_id, created
    finally:
        for entity_id in created:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"helper_type": "input_boolean", "target": entity_id, "confirm": True},
            )
        if area_id is not None:
            await safe_call_tool(
                mcp_client, "ha_remove_area_or_floor", {"kind": "area", "id": area_id}
            )


async def test_an_area_is_switched_except_what_the_target_excludes(
    mcp_client, switches_in_an_area
):
    area_id, (first, second, spared) = switches_in_an_area

    async with MCPAssertions(mcp_client) as mcp:
        reply = await mcp.call_tool_success(
            "ha_call_service",
            {
                "domain": "input_boolean",
                "service": "turn_on",
                "target": {"area_id": area_id, "exclude": {"entity_id": spared}},
            },
        )
        untouched = await mcp.call_tool_success("ha_get_state", {"entity_id": spared})

    assert reply["targets"] == sorted([first, second])
    assert sorted((r["entity_id"], r["state"]) for r in reply["result"]) == [
        (entity_id, "on") for entity_id in sorted([first, second])
    ]
    assert untouched["data"]["state"] == "off"
