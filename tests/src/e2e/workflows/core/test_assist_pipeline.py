"""E2E smoke tests for Assist pipeline tools."""

import asyncio
import json
import time
import uuid

import pytest

from ...utilities.assertions import (
    MCPAssertions,
    safe_call_tool,
)
from ...utilities.topology import component_surface_available
from ...utilities.wait_helpers import wait_for_entity_state

# Budget for a freshly exposed entity to become matchable by the conversation
# agent.
_INTENT_MATCH_TIMEOUT = 20


@pytest.mark.core
class TestAssistPipeline:
    """ha_manage_pipeline over MCP against a live Home Assistant."""

    async def test_a_run_executes_a_matched_intent(self, mcp_client, cleanup_tracker):
        """A matched sentence run through the preferred pipeline turns on a
        throwaway helper through the built-in agent of a running Home
        Assistant, over the MCP transport.

        In the unit tests sentences reach an agent the test registers. Only
        here does Home Assistant's own agent match, and act on, an entity
        exposed through ha_set_entity. Blast radius is one input_boolean
        created here, in a per-worker container.
        """
        friendly_name = f"Assist Run Probe {uuid.uuid4().hex[:8]}"
        create_data = await safe_call_tool(
            mcp_client,
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": friendly_name,
                "config": {"initial": "off"},
            },
        )
        if not create_data.get("success"):
            pytest.skip(f"Could not create the test helper: {create_data}")

        entity_id = create_data.get("entity_id")
        if not entity_id:
            helper_id = create_data.get("data", {}).get("id")
            entity_id = f"input_boolean.{helper_id}" if helper_id else None
        if not entity_id:
            pytest.skip(f"Could not resolve the helper entity_id: {create_data}")

        try:
            cleanup_tracker.track("input_boolean", entity_id)

            assert await wait_for_entity_state(mcp_client, entity_id, "off"), (
                f"{entity_id} never became available"
            )

            async with MCPAssertions(mcp_client) as mcp:
                await mcp.call_tool_success(
                    "ha_set_entity",
                    {"entity_id": entity_id, "expose_to": {"conversation": True}},
                )

            # The new exposure reaches the conversation agent asynchronously, so
            # a sentence sent right away can still come back unmatched. Retry
            # within a budget instead of racing it; a real regression still
            # fails once the budget is spent.
            deadline = time.monotonic() + _INTENT_MATCH_TIMEOUT
            while True:
                async with MCPAssertions(mcp_client) as mcp:
                    data = await mcp.call_tool_success(
                        "ha_manage_pipeline",
                        {
                            "command": "assist_pipeline/run",
                            "data": {
                                "start_stage": "intent",
                                "end_stage": "intent",
                                "input": {"text": f"turn on {friendly_name}"},
                            },
                        },
                    )
                response = _intent_response(data)
                if (
                    response["data"].get("code") != "no_intent_match"
                    or time.monotonic() >= deadline
                ):
                    break
                await asyncio.sleep(1)

            assert response["response_type"] == "action_done", f"Not run: {data}"
            assert entity_id in {
                target.get("id") for target in response["data"]["success"]
            }, f"{entity_id} missing from the reported targets: {data}"
            assert await wait_for_entity_state(mcp_client, entity_id, "on"), (
                f"{entity_id} did not turn on"
            )
        finally:
            # cleanup_tracker only logs; the helper has to be removed by hand,
            # as the other suites that create one do.
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {
                    "helper_type": "input_boolean",
                    "target": entity_id,
                    "confirm": True,
                },
            )


@pytest.mark.core
@pytest.mark.component_topology
async def test_a_tool_of_cores_llm_api_is_called_through_the_component(mcp_client):
    """Core serves no command that calls a tool of an LLM API, so the tool
    reaches one through the component: listed, described and called with no
    conversation agent and no MCP server entry set up. Without the component
    the call says that it needs it."""
    call = {
        "llm_api": "homeassistant",
        "command": "homeassistant__render_template",
        "data": {"template": "{{ 6 * 7 }}"},
    }
    async with MCPAssertions(mcp_client) as mcp:
        if not component_surface_available():
            failure = await mcp.call_tool_failure("ha_manage_pipeline", call)
            assert failure["error"]["code"] == "COMPONENT_NOT_INSTALLED"
            return
        listing = await mcp.call_tool_success("ha_manage_pipeline", {})
        assert {"assist", "homeassistant"} <= listing["llm_apis"].keys()
        described = await mcp.call_tool_success(
            "ha_manage_pipeline",
            {"llm_api": "homeassistant", "command": call["command"]},
        )
        (row,) = described["llm_api"]["tools"]
        assert "template" in row["schema"]["properties"]
        called = await mcp.call_tool_success("ha_manage_pipeline", call)
    assert "42" in json.dumps(called["result"])


def _intent_response(data: dict) -> dict:
    """The conversation response in a run's intent-end event."""
    (intent_end,) = [e for e in data["events"] if e["type"] == "intent-end"]
    return intent_end["data"]["intent_output"]["response"]
