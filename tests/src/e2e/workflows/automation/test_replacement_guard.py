"""Prevent accidental replacement while preserving intentional edits (#2407)."""

from uuid import uuid4

import pytest

from ...utilities.assertions import MCPAssertions


@pytest.mark.automation
async def test_replacing_an_existing_automation_requires_its_hash(
    mcp_client, cleanup_tracker
):
    """A hashless replacement, even with the same alias, leaves the first config intact; a fresh hash or force_replace allows it."""
    mcp = MCPAssertions(mcp_client)
    identifier = f"issue_2407_{uuid4().hex}"
    config = {
        "alias": f"Issue 2407 A {identifier}",
        "initial_state": False,
        "triggers": [{"trigger": "event", "event_type": identifier}],
        "actions": [{"stop": "Throwaway A"}],
    }
    # Custom-ID creation is an existing capability and must remain available.
    cleanup_tracker.track("automation", identifier)
    await mcp.call_tool_success(
        "ha_config_set_automation", {"entity_id": identifier, "config": config}
    )
    before = await mcp.call_tool_success(
        "ha_config_get_automation", {"entity_id": identifier}
    )
    replacement = {**config, "actions": [{"stop": "Throwaway B"}]}
    blocked = await mcp.call_tool_failure(
        "ha_config_set_automation",
        {"entity_id": identifier, "config": replacement},
        expected_error="already exists",
    )
    assert blocked["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    after = await mcp.call_tool_success(
        "ha_config_get_automation", {"entity_id": identifier}
    )
    assert after["config"] == before["config"]
    assert after["config_hash"] == before["config_hash"]

    # Replacing the target remains possible after reading it.
    await mcp.call_tool_success(
        "ha_config_set_automation",
        {
            "entity_id": identifier,
            "config": replacement,
            "config_hash": after["config_hash"],
        },
    )
    renamed = await mcp.call_tool_success(
        "ha_config_get_automation", {"entity_id": identifier}
    )
    assert renamed["config"]["id"] == identifier
    assert renamed["config"]["actions"] == replacement["actions"]

    # force_replace overwrites without a hash; it applies only with config.
    forced = {**config, "actions": [{"stop": "Throwaway C"}]}
    await mcp.call_tool_success(
        "ha_config_set_automation",
        {"entity_id": identifier, "config": forced, "force_replace": True},
    )
    after_force = await mcp.call_tool_success(
        "ha_config_get_automation", {"entity_id": identifier}
    )
    assert after_force["config"]["actions"] == forced["actions"]
    await mcp.call_tool_failure(
        "ha_config_set_automation",
        {"entity_id": identifier, "enabled": False, "force_replace": True},
        expected_error="force_replace",
    )
