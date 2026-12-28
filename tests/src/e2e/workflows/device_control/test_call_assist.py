"""E2E: ``ha_call_assist`` on a demo device of a real Home Assistant.

Core offers the tools, matches the target and acts; only a whole installation
shows that Assist's integrations are loaded and that the call reaches the
device through the component.
"""

import pytest

from ...utilities.assertions import MCPAssertions
from ...utilities.wait_helpers import wait_for_tool_result

pytestmark = pytest.mark.requires_component_surface

COVER = "cover.hall_window"


async def test_a_cover_is_moved_by_a_tool_home_assistant_listed(mcp_client):
    async with MCPAssertions(mcp_client) as mcp:
        await mcp.call_tool_success(
            "ha_set_entity", {"entity_id": COVER, "expose_to": {"conversation": True}}
        )
        listing = await mcp.call_tool_success("ha_call_assist", {})
        tool = next(
            t["name"] for t in listing["tools"] if t["name"].endswith("SetPosition")
        )
        before = await mcp.call_tool_success("ha_get_state", {"entity_id": COVER})
        position = 50 if before["data"]["attributes"]["current_position"] != 50 else 60

        reply = await mcp.call_tool_success(
            "ha_call_assist",
            {"tool": tool, "data": {"name": COVER, "position": position}},
        )

    assert [row["entity_id"] for row in reply["states"]] == [COVER]
    await wait_for_tool_result(
        mcp_client,
        tool_name="ha_get_state",
        arguments={"entity_id": COVER},
        predicate=lambda state: (
            state["data"]["attributes"]["current_position"] == position
        ),
        description="the cover reaches the position",
    )
