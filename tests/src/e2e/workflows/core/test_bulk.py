"""
E2E tests for ha_call_service tool - bulk device operations.

Tests the bulk control functionality for controlling multiple entities
in a single operation.

Note: ha_call_service expects 'operations' parameter as a list of dicts,
each containing 'domain', 'service' and optional 'entity_id', 'target' or
'data' keys. Operations require the ha_mcp_tools component.
"""

import logging
from uuid import uuid4

import pytest

from ...utilities.assertions import (
    MCPAssertions,
    assert_mcp_success,
    parse_mcp_result,
    safe_call_tool,
)
from ...utilities.wait_helpers import wait_for_entity_state

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.requires_component_surface


def create_operations(
    entities: list[str],
    service: str,
    parameters: dict | None = None,
    *,
    domain: str = "light",
) -> list[dict]:
    """Create a service-call operations list."""
    ops = []
    for entity_id in entities:
        op = {"domain": domain, "service": service, "entity_id": entity_id}
        if parameters:
            op["data"] = parameters
        ops.append(op)
    return ops


def _extract_bulk_boolean_entity_id(data: dict) -> str | None:
    """Extract the input_boolean entity_id from a set_helper response."""
    entity_id = data.get("entity_id")
    if not entity_id:
        helper_id = data.get("data", {}).get("id")
        if helper_id:
            entity_id = f"input_boolean.{helper_id}"
    return entity_id


@pytest.mark.asyncio
@pytest.mark.core
class TestBulkControl:
    """Test ha_call_service tool functionality."""

    async def test_operations_mode_rejects_real_group_and_member_conflict(
        self, mcp_client
    ):
        """A real HA group entity plus one of its own members must be rejected.

        This is the live bug the group-safety gate exists to close: a batch
        built from an entity list (operations mode) that names an aggregate
        alongside one of the individual members it already cascades to. Unit
        tests cover the detection logic against mocked state; this drives the
        same gate through a group.set-created group so the check is proven
        against Home Assistant's real entity_id/member_entity_ids shape, not
        just a fixture.
        """
        object_id = f"test_e2e_bulk_conflict_{uuid4().hex[:8]}"
        group_entity_id = f"group.{object_id}"

        async with MCPAssertions(mcp_client) as mcp:
            # Discovered dynamically, not hardcoded to specific demo-platform
            # entities: mirrors test_bulk_control_multiple_lights' own
            # pattern for finding real lights to build a batch from. Routed
            # through call_tool_success (not a bare mcp_client.call_tool) so
            # a real ha_search failure fails the test loudly instead of
            # being silently read as "no entities" and skipped.
            search_data = await mcp.call_tool_success(
                "ha_search", {"domain_filter": "light", "limit": 5}
            )
            results = search_data.get("entities", [])
            if len(results) < 2:
                pytest.skip(
                    "Need at least 2 lights to build a real group for this test"
                )
            member_entity_ids = [r.get("entity_id") for r in results[:2]]

            create_data = await mcp.call_tool_success(
                "ha_config_set_group",
                {
                    "object_id": object_id,
                    "name": "E2E Bulk Conflict Test",
                    "entities": member_entity_ids,
                },
            )
            assert create_data.get("entity_id") == group_entity_id, (
                f"Entity ID mismatch: {create_data}"
            )

            try:
                # The group and one of its own real members in the same
                # batch -- the exact shape that let a group's cascade
                # silently override an entity meant to be spared.
                await mcp.call_tool_failure(
                    "ha_call_service",
                    {
                        "operations": create_operations(
                            [group_entity_id, member_entity_ids[0]],
                            "turn_off",
                            domain="homeassistant",
                        )
                    },
                    expected_error="group/aggregate entity",
                )
                logger.info("Group+member conflict correctly rejected")

                # The group alone is unambiguous and must still dispatch --
                # proves the rejection above is about the conflict, not
                # about the group entity being untouchable.
                await mcp.call_tool_success(
                    "ha_call_service",
                    {
                        "operations": create_operations(
                            [group_entity_id], "turn_off", domain="homeassistant"
                        )
                    },
                )
                logger.info("Group targeted alone dispatched normally")
            finally:
                # safe_call_tool, not mcp.call_tool_success: a cleanup
                # failure here must not raise inside `finally` and mask a
                # real assertion failure from the try block above.
                await safe_call_tool(
                    mcp_client, "ha_config_remove_group", {"object_id": object_id}
                )

    async def test_bulk_turn_on_single_light(self, mcp_client, test_light_entity):
        """Test bulk_control with a single light entity."""
        logger.info(f"Testing ha_call_service turn_on with {test_light_entity}")

        # First turn off the light
        await mcp_client.call_tool(
            "ha_call_service",
            {
                "domain": "light",
                "service": "turn_off",
                "entity_id": test_light_entity,
            },
        )

        operations = create_operations([test_light_entity], "turn_on")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk turn_on single light")

        # Verify response structure
        assert "total_operations" in data, f"Missing total_operations: {data}"
        assert data["total_operations"] == 1, f"Should have 1 operation: {data}"

        logger.info(
            f"Bulk turn_on executed: successful={data.get('successful_commands')}"
        )

        # Verify state changed
        state_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": test_light_entity},
        )
        state_data = parse_mcp_result(state_result)
        if state_data.get("success"):
            current_state = state_data.get("data", {}).get("state")
            logger.info(f"Light state after bulk turn_on: {current_state}")
            assert current_state == "on", f"Light should be on: {current_state}"

    async def test_bulk_turn_off_single_light(self, mcp_client, test_light_entity):
        """Test bulk_control turn_off with a single light entity."""
        logger.info(f"Testing ha_call_service turn_off with {test_light_entity}")

        # First turn on the light
        await mcp_client.call_tool(
            "ha_call_service",
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": test_light_entity,
            },
        )

        operations = create_operations([test_light_entity], "turn_off")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk turn_off single light")
        logger.info(
            f"Bulk turn_off executed: successful={data.get('successful_commands')}"
        )

        # Verify state changed
        state_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": test_light_entity},
        )
        state_data = parse_mcp_result(state_result)
        if state_data.get("success"):
            current_state = state_data.get("data", {}).get("state")
            logger.info(f"Light state after bulk turn_off: {current_state}")
            assert current_state == "off", f"Light should be off: {current_state}"

    async def test_bulk_toggle_single_light(self, mcp_client, test_light_entity):
        """Test bulk_control toggle action."""
        logger.info(f"Testing ha_call_service toggle with {test_light_entity}")

        # Get initial state
        initial_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": test_light_entity},
        )
        initial_data = parse_mcp_result(initial_result)
        initial_state = initial_data.get("data", {}).get("state", "unknown")
        logger.info(f"Initial state: {initial_state}")

        operations = create_operations([test_light_entity], "toggle")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk toggle")
        logger.info(
            f"Bulk toggle executed: successful={data.get('successful_commands')}"
        )

        # Verify state toggled
        state_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": test_light_entity},
        )
        state_data = parse_mcp_result(state_result)
        if state_data.get("success"):
            new_state = state_data.get("data", {}).get("state")
            logger.info(f"State after toggle: {new_state}")
            if initial_state == "on":
                assert new_state == "off", f"Should toggle to off: {new_state}"
            elif initial_state == "off":
                assert new_state == "on", f"Should toggle to on: {new_state}"

    async def test_bulk_control_multiple_lights(self, mcp_client):
        """Test bulk_control with multiple light entities."""
        logger.info("Testing ha_call_service with multiple lights")

        # Search for multiple lights
        search_result = await mcp_client.call_tool(
            "ha_search",
            {"domain_filter": "light", "limit": 5},
        )
        search_data = parse_mcp_result(search_result)

        results = search_data.get("entities", [])

        if len(results) < 2:
            pytest.skip("Need at least 2 lights for multi-entity bulk test")

        light_entities = [r.get("entity_id") for r in results[:3]]
        logger.info(f"Testing with lights: {light_entities}")

        # Bulk turn on
        operations = create_operations(light_entities, "turn_on")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk turn_on multiple lights")

        # Check response indicates multiple entities
        total = data.get("total_operations", 0)
        logger.info(f"Bulk controlled {total} entities")
        assert total >= 2, f"Should control multiple entities: {total}"

        # Bulk turn off
        operations = create_operations(light_entities, "turn_off")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        assert_mcp_success(result, "Bulk turn_off multiple lights")
        logger.info("Multiple lights bulk turn_off executed")

    async def test_bulk_control_with_parameters(self, mcp_client, test_light_entity):
        """Test bulk_control with additional parameters (brightness)."""
        logger.info(f"Testing ha_call_service with parameters on {test_light_entity}")

        operations = create_operations(
            [test_light_entity], "turn_on", {"brightness_pct": 30}
        )
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk turn_on with brightness")
        logger.info(
            f"Bulk with brightness executed: successful={data.get('successful_commands')}"
        )

        # Verify brightness was applied
        state_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": test_light_entity},
        )
        state_data = parse_mcp_result(state_result)
        if state_data.get("success"):
            attrs = state_data.get("data", {}).get("attributes", {})
            if "brightness" in attrs:
                brightness = attrs.get("brightness", 0)
                logger.info(f"Brightness after bulk set: {brightness}")
                # 30% = ~77 brightness (0-255)
                assert 50 <= brightness <= 100, (
                    f"Brightness should be around 77: {brightness}"
                )

    async def test_bulk_control_empty_operations(self, mcp_client):
        """An empty operations list is rejected before anything dispatches."""
        logger.info("Testing ha_call_service with empty operations list")

        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_failure(
                "ha_call_service",
                {"operations": []},
                expected_error="No operations provided",
            )
        logger.info("Empty operations list properly returned error")

    async def test_bulk_control_mixed_domains(self, mcp_client):
        """Test bulk_control with entities from different domains."""
        logger.info("Testing ha_call_service with mixed domains")

        # Search for light and switch entities
        light_result = await mcp_client.call_tool(
            "ha_search",
            {"domain_filter": "light", "limit": 2},
        )
        light_data = parse_mcp_result(light_result)
        light_results = light_data.get("entities", [])

        switch_result = await mcp_client.call_tool(
            "ha_search",
            {"domain_filter": "switch", "limit": 2},
        )
        switch_data = parse_mcp_result(switch_result)
        switch_results = switch_data.get("entities", [])

        entities = []
        if light_results:
            entities.append(light_results[0].get("entity_id"))
        if switch_results:
            entities.append(switch_results[0].get("entity_id"))

        if len(entities) < 2:
            pytest.skip("Need both light and switch entities for mixed domain test")

        logger.info(f"Testing with mixed entities: {entities}")

        operations = create_operations(entities, "toggle", domain="homeassistant")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations},
        )

        data = assert_mcp_success(result, "Bulk toggle mixed domains")
        logger.info(
            f"Mixed domain bulk toggle executed: total={data.get('total_operations')}"
        )

    async def test_bulk_control_nonexistent_entity(self, mcp_client, test_light_entity):
        """The valid row runs and the missing entity row fails on its own."""
        logger.info("Testing ha_call_service with non-existent entity")

        missing_entity = "light.nonexistent_test_xyz_12345"
        operations = create_operations(
            [test_light_entity], "turn_on"
        ) + create_operations([missing_entity], "turn_on")
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_success(
                "ha_call_service", {"operations": operations}
            )

        assert data.get("success") is True, data
        assert data.get("successful_commands") == 1, data
        assert data.get("failed_commands") == 1, data
        assert data.get("skipped_operations") == 1, data
        skipped = data.get("skipped_details", [])
        assert len(skipped) == 1, data
        failed = skipped[0]
        assert failed.get("operation", {}).get("entity_id") == missing_entity, failed
        assert failed.get("error", {}).get("code") == "ENTITY_NOT_FOUND", failed
        assert missing_entity in failed.get("error", {}).get("message", ""), failed

    async def test_bulk_control_parallel_execution(self, mcp_client):
        """Test bulk_control with parallel execution (default)."""
        logger.info("Testing ha_call_service parallel execution")

        # Search for lights
        search_result = await mcp_client.call_tool(
            "ha_search",
            {"domain_filter": "light", "limit": 3},
        )
        search_data = parse_mcp_result(search_result)

        results = search_data.get("entities", [])

        if len(results) < 2:
            pytest.skip("Need at least 2 lights for parallel test")

        light_entities = [r.get("entity_id") for r in results[:3]]

        operations = create_operations(light_entities, "turn_on")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations, "parallel": True},
        )

        data = assert_mcp_success(result, "Bulk parallel execution")
        # Verify operations completed
        total = data.get("total_operations", 0)
        assert total >= 2, f"Should have completed operations: {total}"
        assert data.get("execution_mode") == "parallel", data

        exec_mode = data.get("execution_mode", "not_reported")
        logger.info(f"Parallel execution completed: {exec_mode}")

    async def test_bulk_control_sequential_execution(self, mcp_client):
        """Test bulk_control with sequential execution parameter."""
        logger.info("Testing ha_call_service sequential execution")

        # Search for lights
        search_result = await mcp_client.call_tool(
            "ha_search",
            {"domain_filter": "light", "limit": 3},
        )
        search_data = parse_mcp_result(search_result)

        results = search_data.get("entities", [])

        if len(results) < 2:
            pytest.skip("Need at least 2 lights for sequential test")

        light_entities = [r.get("entity_id") for r in results[:3]]

        operations = create_operations(light_entities, "turn_off")
        result = await mcp_client.call_tool(
            "ha_call_service",
            {"operations": operations, "parallel": False},
        )

        data = assert_mcp_success(result, "Bulk sequential execution")
        assert data.get("execution_mode") == "sequential", data
        exec_mode = data.get("execution_mode", "not_reported")
        logger.info(f"Execution completed with mode: {exec_mode}")

        # Verify operations completed
        total = data.get("total_operations", 0)
        assert total >= 2, f"Should have completed operations: {total}"

    async def test_target_area_dispatch_with_exclusion(self, mcp_client):
        """A plain call with target.area_id and exclude reaches only visible matches."""
        suffix = uuid4().hex[:8]
        area_id: str | None = None
        entity_ids: list[str] = []
        excluded_id: str | None = None
        try:
            async with MCPAssertions(mcp_client) as mcp:
                area_data = await mcp.call_tool_success(
                    "ha_set_area_or_floor",
                    {"kind": "area", "name": f"Target area {suffix}"},
                )
                area_id = area_data["area_id"]
                for label in ("one", "two", "excluded"):
                    create_data = await mcp.call_tool_success(
                        "ha_config_set_helper",
                        {
                            "helper_type": "input_boolean",
                            "name": f"Target area {label} {suffix}",
                            "config": {"initial": False},
                        },
                    )
                    entity_id = _extract_bulk_boolean_entity_id(create_data)
                    assert entity_id, f"Missing helper entity_id: {create_data}"
                    entity_ids.append(entity_id)
                    await mcp.call_tool_success(
                        "ha_set_entity",
                        {"entity_id": entity_id, "area_id": area_id},
                    )
                    if label == "excluded":
                        excluded_id = entity_id
                for entity_id in entity_ids:
                    assert await wait_for_entity_state(mcp_client, entity_id, "off"), (
                        f"Helper {entity_id} was not ready"
                    )
                assert excluded_id is not None
                data = await mcp.call_tool_success(
                    "ha_call_service",
                    {
                        "domain": "input_boolean",
                        "service": "turn_on",
                        "target": {
                            "area_id": area_id,
                            "exclude": {"entity_id": excluded_id},
                        },
                    },
                )
                assert data.get("success") is True, data
                assert data.get("target", {}).get("area_id") == area_id, data

            for entity_id in entity_ids:
                if entity_id == excluded_id:
                    excluded_state = await mcp_client.call_tool(
                        "ha_get_state", {"entity_id": entity_id}
                    )
                    state_data = parse_mcp_result(excluded_state)
                    state = state_data.get("data", {}).get("state")
                    assert state == "off", (
                        f"Excluded helper {entity_id} must stay off: {state_data}"
                    )
                else:
                    assert await wait_for_entity_state(mcp_client, entity_id, "on"), (
                        f"Area helper {entity_id} was not turned on"
                    )
        finally:
            for entity_id in entity_ids:
                await safe_call_tool(
                    mcp_client,
                    "ha_remove_helpers_integrations",
                    {
                        "helper_type": "input_boolean",
                        "target": entity_id,
                        "confirm": True,
                    },
                )
            if area_id is not None:
                await safe_call_tool(
                    mcp_client,
                    "ha_remove_area_or_floor",
                    {"kind": "area", "id": area_id},
                )


@pytest.mark.asyncio
@pytest.mark.core
async def test_bulk_control_with_input_booleans(mcp_client, cleanup_tracker):
    """Test bulk_control with input_boolean helpers."""
    logger.info("Testing ha_call_service with input_boolean helpers")

    # Create two test input_booleans
    entity_ids = []
    for i in range(2):
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": f"Bulk Test Boolean {i + 1}",
                "config": {"initial": "off"},
            },
        )
        create_data = parse_mcp_result(create_result)
        if create_data.get("success"):
            entity_id = _extract_bulk_boolean_entity_id(create_data)
            if entity_id:
                entity_ids.append(entity_id)
                cleanup_tracker.track("input_boolean", entity_id)
                logger.info(f"Created: {entity_id}")

    if len(entity_ids) < 2:
        pytest.skip("Could not create test input_booleans")

    # Bulk turn on
    operations = create_operations(entity_ids, "turn_on", domain="input_boolean")
    result = await mcp_client.call_tool(
        "ha_call_service",
        {"operations": operations},
    )

    data = assert_mcp_success(result, "Bulk turn_on input_booleans")
    logger.info(
        f"Bulk turn_on input_booleans executed: total={data.get('total_operations')}"
    )

    # Verify states changed
    for entity_id in entity_ids:
        state_result = await mcp_client.call_tool(
            "ha_get_state",
            {"entity_id": entity_id},
        )
        state_data = parse_mcp_result(state_result)
        if state_data.get("success"):
            state = state_data.get("data", {}).get("state")
            logger.info(f"{entity_id} state: {state}")
            assert state == "on", f"{entity_id} should be on: {state}"

    # Cleanup
    for entity_id in entity_ids:
        await mcp_client.call_tool(
            "ha_remove_helpers_integrations",
            {"helper_type": "input_boolean", "target": entity_id, "confirm": True},
        )
    logger.info("Test input_booleans cleaned up")
