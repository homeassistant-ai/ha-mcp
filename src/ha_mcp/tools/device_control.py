"""Device operation status tools.

The server keeps an in-memory operation registry that the WebSocket listener
updates as state changes arrive. This module reads that registry.
"""

import asyncio
import json
import time
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantClient,
)
from ..config import get_global_settings
from ..errors import (
    ErrorCode,
    create_error_response,
)
from ..utils.operation_manager import get_operation_from_memory
from .helpers import raise_tool_error


class DeviceControlTools:
    """Device operation status tools."""

    def __init__(self, client: HomeAssistantClient | None = None):
        """Initialize device control tools."""
        # Only load settings if client not provided
        if client is None:
            self.settings = get_global_settings()
            self.client = HomeAssistantClient()
        else:
            self.settings = None  # type: ignore[assignment]
            self.client = client

    async def get_device_operation_status(
        self, operation_id: str, timeout_seconds: float = 10
    ) -> dict[str, Any]:
        """Check status of a device operation, waiting up to ``timeout_seconds`` for completion.

        Polls the in-memory operation registry (mutated by the WebSocket
        listener as state changes arrive) while the operation is pending, at
        0.2s intervals except for a final shorter poll that lands exactly on
        the deadline. Returns the final structured status —
        completed/failed/timeout/pending — stored in the operation registry.
        """
        operation = get_operation_from_memory(operation_id)

        if not operation:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    "Operation not found or expired",
                    suggestions=[
                        "Operation may have been cleaned up after completion",
                        "Check operation ID spelling",
                        "Use ha_call_service(operations=[...]) to start a new operation",
                    ],
                    context={"operation_id": operation_id},
                )
            )

        # Wait up to timeout_seconds for the operation to leave the pending state.
        # The WebSocket listener mutates operation.status as state changes arrive,
        # so polling memory is sufficient — no need to subscribe again. Uses
        # time.monotonic() so the deadline can be cleanly patched in tests.
        if operation.status.value == "pending" and timeout_seconds > 0:
            deadline = time.monotonic() + timeout_seconds
            while operation.status.value == "pending":
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(0.2, remaining))
                refreshed = get_operation_from_memory(operation_id)
                if refreshed is None:
                    raise_tool_error(
                        create_error_response(
                            ErrorCode.RESOURCE_NOT_FOUND,
                            "Operation cleaned up during status poll",
                            suggestions=[
                                "Operation may have completed and been purged before "
                                + "verification finished",
                                "Use ha_call_service(operations=[...]) to start a new operation",
                            ],
                            context={"operation_id": operation_id},
                        )
                    )
                operation = refreshed

        # Check operation status
        if operation.status.value == "completed":
            return {
                "operation_id": operation_id,
                "status": "completed",
                "success": True,
                "entity_id": operation.entity_id,
                "action": operation.action,
                "final_state": operation.result_state,
                "duration_ms": operation.duration_ms,
                "message": f"Device {operation.entity_id} successfully {operation.action}",
                "verification_method": "websocket_state_change",
                "details": {
                    "service_call": {
                        "domain": operation.service_domain,
                        "service": operation.service_name,
                        "data": operation.service_data,
                    },
                    "expected_state": operation.expected_state,
                    "actual_state": operation.result_state,
                },
            }

        elif operation.status.value == "failed":
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    operation.error_message or "Device operation failed",
                    context={
                        "operation_id": operation_id,
                        "entity_id": operation.entity_id,
                        "action": operation.action,
                        "duration_ms": operation.duration_ms,
                    },
                    suggestions=[
                        "Check if device is available and responding",
                        "Verify device supports the requested action",
                        "Check Home Assistant logs for error details",
                        "Try a simpler action like toggle",
                    ],
                )
            )

        elif operation.status.value == "timeout":
            raise_tool_error(
                create_error_response(
                    ErrorCode.TIMEOUT_OPERATION,
                    f"Operation timed out after {operation.timeout_ms}ms",
                    context={
                        "operation_id": operation_id,
                        "entity_id": operation.entity_id,
                        "action": operation.action,
                        "elapsed_ms": operation.elapsed_ms,
                    },
                    suggestions=[
                        "Device may be slow to respond or offline",
                        "Check device connectivity",
                        "Try increasing timeout for slow devices",
                        "Verify device is powered on",
                    ],
                )
            )

        else:  # pending
            return {
                "operation_id": operation_id,
                "status": "pending",
                "entity_id": operation.entity_id,
                "action": operation.action,
                "elapsed_ms": operation.elapsed_ms,
                "timeout_in_ms": operation.timeout_ms,
                "time_remaining_ms": operation.timeout_ms - operation.elapsed_ms,
                "message": f"Waiting for {operation.entity_id} to respond to {operation.action}...",
                "expected_state": operation.expected_state,
                "monitoring": "websocket_state_changes",
                "tips": [
                    "Operation will auto-complete when device state changes",
                    "Physical devices may take 1-3 seconds to respond",
                    "Call ha_get_operation_status again to check for updates",
                ],
            }

    async def get_bulk_operation_status(
        self, operation_ids: list[str], timeout_seconds: float = 10
    ) -> dict[str, Any]:
        """
        Check status of multiple operations.

        Polls all operations concurrently under one shared
        ``timeout_seconds`` window, so the wall time is bounded by the
        window rather than growing with the batch size. Per-item failures
        become structured entries in ``detailed_results`` rather than
        aborting the batch.

        Args:
            operation_ids: List of operation IDs to check
            timeout_seconds: Wait window applied to every operation

        Returns:
            Status summary for all operations
        """
        if not operation_ids:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_MISSING_PARAMETER,
                    "No operation IDs provided",
                    suggestions=[
                        "Pass the non-empty operation_ids a batch returned; a component-confirmed batch returns operation_ids: [] because each row is confirmed inline, so read its results or use ha_get_state"
                    ],
                )
            )

        # Check all operations concurrently under one shared wait window.
        # Per-item failures must not abort the batch: get_device_operation_status
        # raises ToolError for failed / timed-out / not-found operations, so each
        # one is caught and folded back into detailed_results as a structured
        # entry — otherwise the first bad operation would discard the status of
        # every other one. The whole parsed error payload is preserved (context
        # keys like entity_id / duration_ms sit at its top level), with the
        # batch "status" field layered on for the summary counts.
        error_code_to_status = {
            ErrorCode.SERVICE_CALL_FAILED.value: "failed",
            ErrorCode.TIMEOUT_OPERATION.value: "timeout",
            ErrorCode.RESOURCE_NOT_FOUND.value: "not_found",
        }

        async def check_one(op_id: str) -> dict[str, Any]:
            try:
                return await self.get_device_operation_status(
                    op_id, timeout_seconds=timeout_seconds
                )
            except ToolError as e:
                try:
                    err = json.loads(str(e))
                except ValueError:
                    err = {"success": False, "error": {"message": str(e)}}
                error_info = err.get("error") or {}
                return {
                    **err,
                    "operation_id": op_id,
                    "status": error_code_to_status.get(
                        error_info.get("code", ""), "failed"
                    ),
                }

        statuses = list(
            await asyncio.gather(*(check_one(op_id) for op_id in operation_ids))
        )

        # Summarize results
        completed = len([s for s in statuses if s.get("status") == "completed"])
        failed = len([s for s in statuses if s.get("status") in ["failed", "timeout"]])
        not_found = len([s for s in statuses if s.get("status") == "not_found"])
        pending = len([s for s in statuses if s.get("status") == "pending"])

        # The batch call itself succeeded; per-item failures live inside
        # detailed_results (batch-item pattern). Top-level ``success`` is
        # the repo-wide response contract every tool return carries.
        return {
            "success": True,
            "total_operations": len(operation_ids),
            "completed": completed,
            "failed": failed,
            "not_found": not_found,
            "pending": pending,
            "all_complete": pending == 0,
            "summary": {
                "success_rate": f"{completed}/{len(operation_ids)}",
                # Terminal fraction (nothing left in flight) — consistent
                # with all_complete; success_rate carries the successful
                # fraction separately.
                "completion_percentage": (
                    (completed + failed + not_found) / len(operation_ids)
                )
                * 100,
            },
            "detailed_results": statuses,
            "recommendations": (
                [
                    "Wait a few seconds and check again if operations are pending",
                    "Check failed operations for specific error messages",
                    "Retry failed operations with different parameters if needed",
                ]
                if pending > 0 or failed > 0 or not_found > 0
                else ["All operations completed successfully!"]
            ),
        }


def create_device_control_tools(
    client: HomeAssistantClient | None = None,
) -> DeviceControlTools:
    """Create device control tools instance."""
    return DeviceControlTools(client)
