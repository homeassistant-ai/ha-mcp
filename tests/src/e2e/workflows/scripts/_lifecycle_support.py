"""Helpers shared by the script lifecycle E2E tests."""

import ast
import asyncio
import json
import logging
import time
from typing import Any

from ...utilities.wait_helpers import _POLLING_TRANSIENT_ERRORS

logger = logging.getLogger(__name__)


def enhanced_parse_mcp_result(result) -> dict[str, Any]:
    """Enhanced MCP result parser with better error handling."""
    # Same passthrough contract as the shared utilities.assertions helper:
    # an already-parsed dict comes back unchanged.
    if isinstance(result, dict):
        return result
    try:
        if hasattr(result, "content") and result.content:
            response_text = str(result.content[0].text)
            try:
                # First try standard JSON parsing
                return json.loads(response_text)
            except json.JSONDecodeError:
                # Try parsing with Python literal evaluation
                try:
                    fixed_text = (
                        response_text.replace("true", "True")
                        .replace("false", "False")
                        .replace("null", "None")
                    )
                    return ast.literal_eval(fixed_text)
                except SyntaxError, NameError, ValueError, TypeError:
                    # Return raw response if parsing fails
                    return {"raw_response": response_text, "parse_error": True}

        # Fallback for other result formats
        return {
            "content": (
                str(result.content[0]) if hasattr(result, "content") else str(result)
            )
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to parse MCP result: {e}")
        return {"error": "Failed to parse result", "exception": str(e)}


def extract_script_config(get_data: dict[str, Any]) -> dict[str, Any]:
    """Extract script configuration from a ha_config_get_script response.

    ``config`` is the script body. It used to be the REST envelope, so this
    helper unwrapped a second ``config`` key; doing that now would corrupt a
    script whose body legitimately carries one.
    """
    config = get_data.get("config", {})
    return config if isinstance(config, dict) else {}


def wait_for_script_registration(script_count: int = 1) -> int:
    """Calculate appropriate wait time for script registration."""
    # In Docker test environment, scripts may need more time to register
    # Increased base wait time and cap to handle Docker environment delays
    base_wait = 3
    scaled_wait = base_wait + (script_count * 0.8)
    return min(int(scaled_wait), 12)  # Increased cap from 5s to 12s


def validate_script_sequence(
    sequence: list[dict[str, Any]], expected_steps: int
) -> bool:
    """Validate script sequence structure."""
    if not isinstance(sequence, list):
        return False
    if len(sequence) != expected_steps:
        return False

    # Validate each step has required structure
    for step in sequence:
        if not isinstance(step, dict):
            return False
        # Each step should have either 'service'/'action' or 'delay' or other valid keys
        valid_keys = [
            "service",
            "action",
            "delay",
            "condition",
            "choose",
            "repeat",
            "parallel",
        ]
        if not any(key in step for key in valid_keys):
            return False

    return True


async def verify_script_exists_and_registered(
    mcp_client, script_id: str, timeout: int = 15, poll_interval: float = 1.0
) -> bool:
    """
    Wait for script to be registered and discoverable in Home Assistant.

    This function addresses timing issues where scripts are created but not
    immediately discoverable through the management API or entity registry.
    """
    start_time = time.monotonic()
    script_entity = f"script.{script_id}"

    logger.info(
        f"⏳ Waiting for script {script_entity} to be registered (timeout: {timeout}s)"
    )

    while time.monotonic() - start_time < timeout:
        try:
            # Method 1: Try to get script config via management API
            get_result = await mcp_client.call_tool(
                "ha_config_get_script", {"script_id": script_id}
            )
            get_data = enhanced_parse_mcp_result(get_result)
            if get_data.get("success") and get_data.get("config"):
                logger.info(f"✅ Script {script_entity} found via management API")
                return True

            # Method 2: Try to get script state via entity API
            state_result = await mcp_client.call_tool(
                "ha_get_state", {"entity_id": script_entity}
            )
            state_data = enhanced_parse_mcp_result(state_result)
            if state_data.get("success"):
                logger.info(f"✅ Script {script_entity} found via state API")
                return True

            # Method 3: Try to search for the script entity
            search_result = await mcp_client.call_tool(
                "ha_search",
                {"query": script_id, "domain_filter": "script", "limit": 5},
            )
            search_data = enhanced_parse_mcp_result(search_result)
            search_results = (
                search_data.get("entities", []) if search_data.get("success") else []
            )

            for result in search_results:
                if result.get("entity_id") == script_entity:
                    logger.info(f"✅ Script {script_entity} found via search API")
                    return True

        except _POLLING_TRANSIENT_ERRORS as e:
            logger.debug(f"Script registration check failed: {e}")

        elapsed = time.monotonic() - start_time
        logger.debug(
            f"🔍 Script {script_entity} not yet registered (elapsed: {elapsed:.1f}s)"
        )
        await asyncio.sleep(poll_interval)

    logger.warning(f"⚠️ Script {script_entity} was not registered within {timeout}s")
    return False


async def verify_script_execution_state(
    mcp_client,
    script_entity: str,
    timeout: int = 15,  # Increased from 10s to 15s
) -> dict[str, Any]:
    """Verify script execution by checking state changes with retry logic."""
    start_time = time.monotonic()
    consecutive_failures = 0
    max_consecutive_failures = 3

    while time.monotonic() - start_time < timeout:
        try:
            state_result = await mcp_client.call_tool(
                "ha_get_state", {"entity_id": script_entity}
            )

            state_data = enhanced_parse_mcp_result(state_result)
            if state_data.get("success"):
                return state_data

            consecutive_failures = 0  # Reset on successful API call
        except _POLLING_TRANSIENT_ERRORS as e:
            consecutive_failures += 1
            logger.debug(
                f"State check failed ({consecutive_failures}/{max_consecutive_failures}): {e}"
            )

            # If too many consecutive failures, increase wait time
            if consecutive_failures >= max_consecutive_failures:
                logger.debug(
                    f"Multiple consecutive failures for {script_entity}, extending wait time"
                )
                consecutive_failures = 0

    logger.warning(f"Could not verify state for {script_entity} within {timeout}s")
    return {"success": False, "timeout": True}


def create_test_script_config(
    name: str,
    sequence: list[dict[str, Any]] | None = None,
    mode: str = "single",
    **kwargs,
) -> dict[str, Any]:
    """Create a standardized test script configuration."""
    if sequence is None:
        sequence = [{"delay": {"seconds": 1}}]

    config = {
        "alias": f"Test {name} Script",
        "description": f"E2E test script for {name} - safe to delete",
        "sequence": sequence,
        "mode": mode,
    }

    # Add any additional configuration
    config.update(kwargs)

    return config


async def verify_bulk_scripts(mcp, created_scripts):
    """Fetch and validate each created script's config; return those verified."""
    logger.info("🔍 Verifying all scripts exist...")
    verified_scripts = []
    for script_id, script_entity in created_scripts:
        try:
            get_data = await mcp.call_tool_success(
                "ha_config_get_script", {"script_id": script_id}
            )

            config = extract_script_config(get_data)
            assert "alias" in config, f"Alias missing for {script_entity}: {config}"
            assert "sequence" in config, (
                f"Sequence missing for {script_entity}: {config}"
            )
            assert validate_script_sequence(
                config.get("sequence", []), len(config.get("sequence", []))
            ), f"Invalid sequence for {script_entity}"

            verified_scripts.append((script_id, script_entity))
            logger.info(f"✅ Verified: {script_entity} - {config.get('alias')}")

        except Exception as e:  # noqa: BLE001
            logger.error(f"❌ Failed to verify {script_entity}: {e}")
    return verified_scripts
