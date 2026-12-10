"""E2E smoke tests for Assist pipeline tools."""

import asyncio
import logging
import time

import pytest

from ...utilities.assertions import (
    MCPAssertions,
    safe_call_tool,
)
from ...utilities.wait_helpers import wait_for_entity_state

logger = logging.getLogger(__name__)

# Budget for a freshly exposed entity to become matchable by the conversation
# agent.
_INTENT_MATCH_TIMEOUT = 20


@pytest.mark.core
class TestAssistPipeline:
    """ha_manage_pipeline over MCP against a live Home Assistant: process, and
    config writes Core accepts or refuses."""

    async def test_process_executes_a_matched_intent(self, mcp_client, cleanup_tracker):
        """A matched sentence turns on a throwaway helper through the built-in
        agent of a running Home Assistant, over the MCP transport.

        In the unit tests the built-in agent only declines a sentence;
        matched sentences are answered by an agent they register or by an
        automation's conversation trigger. Only here does Home Assistant's
        own agent match, and act on, an entity exposed through
        ha_set_entity. Blast radius is one input_boolean created here, in a
        per-worker container.
        """
        logger.info("Testing ha_manage_pipeline process executing an intent...")

        friendly_name = "Assist Process Probe"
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
                preferred = await mcp.call_tool_success(
                    "ha_manage_pipeline", {"action": "get"}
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
                        {"action": "process", "sentence": f"turn on {friendly_name}"},
                    )
                if (
                    data.get("error_code") != "no_intent_match"
                    or time.monotonic() >= deadline
                ):
                    break
                await asyncio.sleep(1)

            assert data["response_type"] == "action_done", f"Intent not run: {data}"
            # The pipeline route, not a direct conversation call, answered.
            assert data["pipeline_id"] == preferred["pipeline"]["id"]
            assert data["service_calls"]["success"], f"No target reported: {data}"
            assert entity_id in {
                target.get("id") for target in data["service_calls"]["success"]
            }, f"{entity_id} missing from the reported targets: {data}"
            assert data["service_calls"]["failed"] == []
            assert "warnings" not in data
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

    async def test_update_passes_core_refusing_a_field_through_unchanged(
        self, mcp_client
    ):
        """Over the MCP transport, Core's own refusal of a config field reaches
        the caller, and the stored pipeline stays as it was."""
        async with MCPAssertions(mcp_client) as mcp:
            before = await mcp.call_tool_success(
                "ha_manage_pipeline", {"action": "get"}
            )
            pipeline_id = before["pipeline"]["id"]
            data = await mcp.call_tool_failure(
                "ha_manage_pipeline",
                {
                    "action": "update",
                    "pipeline_id": pipeline_id,
                    "config": {"wake_word": "jarvis"},
                },
                expected_error="wake_word",
            )
            after = await mcp.call_tool_success(
                "ha_manage_pipeline", {"action": "get", "pipeline_id": pipeline_id}
            )

        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert data["ha_error_code"] == "invalid_format"
        assert after["pipeline"] == before["pipeline"]

    async def test_update_writes_a_native_field_through(self, mcp_client):
        """A field Core accepts reaches the stored pipeline unchanged."""
        async with MCPAssertions(mcp_client) as mcp:
            created = await mcp.call_tool_success(
                "ha_manage_pipeline",
                {"action": "create", "config": {"name": "E2E update probe"}},
            )
            pipeline_id = created["pipeline_id"]
            try:
                await mcp.call_tool_success(
                    "ha_manage_pipeline",
                    {
                        "action": "update",
                        "pipeline_id": pipeline_id,
                        "config": {"name": "E2E update probe renamed"},
                    },
                )
                after = await mcp.call_tool_success(
                    "ha_manage_pipeline", {"action": "get", "pipeline_id": pipeline_id}
                )
            finally:
                await safe_call_tool(
                    mcp_client,
                    "ha_manage_pipeline",
                    {"action": "delete", "pipeline_id": pipeline_id},
                )

        assert after["pipeline"]["name"] == "E2E update probe renamed"
