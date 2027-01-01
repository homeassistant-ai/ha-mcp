"""E2E: ``ha_call_assist`` on a demo device and on Core's LLM API.

Core offers the tools, matches the target and acts; only a whole installation
shows that Assist's integrations are loaded and that the call reaches the
device through the component.
"""

import json

import pytest

from ...utilities.assertions import MCPAssertions
from ...utilities.core_tools import core_tools_expected
from ...utilities.topology import component_surface_available
from ...utilities.wait_helpers import wait_for_tool_result

COVER = "cover.hall_window"


@pytest.mark.requires_component_surface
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


@pytest.mark.core
@pytest.mark.component_topology
async def test_a_tool_of_cores_llm_api_is_called_through_the_component(
    mcp_client, ha_client
):
    """Core serves no command that calls a tool of an LLM API, so the tool
    reaches one through the component: listed, described and called with no
    conversation agent and no MCP server entry set up. Without the component
    the call says that it needs it."""
    call = {
        "llm_api": "homeassistant",
        "tool": "homeassistant__render_template",
        "data": {"template": "{{ 6 * 7 }}"},
    }
    async with MCPAssertions(mcp_client) as mcp:
        if not component_surface_available():
            failure = await mcp.call_tool_failure("ha_call_assist", call)
            assert failure["error"]["code"] == "COMPONENT_NOT_INSTALLED"
            return
        listing = await mcp.call_tool_success("ha_call_assist", {})
        assert {"assist", "homeassistant"} <= listing["llm_apis"].keys()
        described = await mcp.call_tool_success(
            "ha_call_assist",
            {"llm_api": "homeassistant", "tool": call["tool"]},
        )
        (row,) = described["llm_api"]["tools"]
        assert "template" in row["schema"]["properties"]
        called = await mcp.call_tool_success("ha_call_assist", call)
        api = await mcp.call_tool_success(
            "ha_call_assist", {"llm_api": "homeassistant"}
        )
        assert "config__list_users" not in api["llm_api"]["tools"]
        catalog = await mcp.call_tool_success(
            "ha_list_services", {"catalog": "llm_tools", "query": "config__list_users"}
        )
        # Core has the tool since 2027.1.
        assert catalog["services"] or not await core_tools_expected(ha_client)
        for row in catalog["services"].values():
            refused = await mcp.call_tool_failure(
                "ha_call_assist",
                {"llm_api": row["api"], "tool": row["name"], "data": {}},
            )
            assert "refused by policy" in refused["error"]["message"]
    assert "42" in json.dumps(called["result"])
