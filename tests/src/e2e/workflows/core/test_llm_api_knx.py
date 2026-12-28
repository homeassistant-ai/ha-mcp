"""ha_manage_pipeline reaches another integration's LLM API: Core's KNX.

Removing the KNX entry does not unload the integration: Home Assistant keeps
``knx`` and its services until Core restarts, which other tests notice (a
``knx:`` YAML edit then no longer needs a restart, and reload-all fails on the
entry-less integration). ``leaves_integration_loaded`` therefore schedules this
module as the last work of its worker.
"""

import pytest

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.cleanup import CleanupSteps

pytestmark = [
    pytest.mark.core,
    pytest.mark.requires_component_surface,
    pytest.mark.leaves_integration_loaded,
]


async def test_another_integrations_llm_api_is_listed_described_and_called(
    mcp_client,
):
    """An integration's own LLM API was reachable only through a conversation
    agent or Home Assistant's MCP server (#3405). Core's KNX integration
    registers one; in routing mode it sets up without a gateway, and its data
    point tools need no bus."""
    describe_dpt = {"llm_api": "knx", "command": "describe_dpt"}
    flow = {"domain": "knx"}
    entry_id: str | None = None
    try:
        async with MCPAssertions(mcp_client) as mcp:
            opened = await mcp.call_tool_success("ha_set_integration", flow)
            flow["flow_id"] = opened["flow_id"]
            await mcp.call_tool_success(
                "ha_set_integration",
                {**flow, "config": {"connection_type": "routing"}},
            )
            created = await mcp.call_tool_success(
                "ha_set_integration",
                {
                    **flow,
                    "config": {
                        "individual_address": "0.0.240",
                        "routing_secure": False,
                        "multicast_group": "224.0.23.12",
                        "multicast_port": 3671,
                    },
                },
            )
            entry_id = created["entry_id"]

            listing = await mcp.call_tool_success("ha_manage_pipeline", {})
            assert "knx" in listing["llm_apis"]

            api = (
                await mcp.call_tool_success("ha_manage_pipeline", {"llm_api": "knx"})
            )["llm_api"]
            assert api["api_prompt"]
            # Core 2027.1 prefixes the tool names with the integration's domain:
            # name the tool once 2027.1 is released.
            (describe_dpt["command"],) = (
                name for name in api["tools"] if name.endswith("describe_dpt")
            )

            described = await mcp.call_tool_success("ha_manage_pipeline", describe_dpt)
            (row,) = described["llm_api"]["tools"]
            assert "dpt" in row["schema"]["properties"]

            called = await mcp.call_tool_success(
                "ha_manage_pipeline", {**describe_dpt, "data": {"dpt": "9.001"}}
            )
            assert called["result"]["dpt"]["value_type"] == "temperature"

            refused = await mcp.call_tool_failure(
                "ha_manage_pipeline", {**describe_dpt, "data": {"dtp": "9.001"}}
            )
            # The tool's own refusal of the misspelled field, not a failure of
            # the component.
            assert "dtp" in refused["error"]["message"]
    finally:
        with CleanupSteps() as cleanup:
            if entry_id is not None:
                with cleanup.step():
                    async with MCPAssertions(mcp_client) as mcp:
                        await mcp.call_tool_success(
                            "ha_remove_helpers_integrations",
                            {"target": entry_id, "confirm": True},
                        )
            elif "flow_id" in flow:
                with cleanup.step():
                    await safe_call_tool(
                        mcp_client, "ha_set_integration", {**flow, "abort": True}
                    )
