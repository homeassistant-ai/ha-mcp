"""An integration's own ``<domain>/`` WebSocket commands, the API its panel uses.

Core registers each command with its request schema; the component's
``integration_commands`` bridge describes those schemas. Core validates every
call against its schema before the handler runs, so a call is sent as given
and Core's error message and code are returned. Core marks no command as read-only, so
sending one is a write.
"""

import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .backup_access import guard_snapshot_route
from .config_entry_flow import is_component_domain, refuse_component_entry
from .config_entry_flow_errors import ReconfigureStatus
from .core_contract import command_payload, integration_commands
from .helpers import extract_tool_error_message, raise_tool_error, ws_failure_code
from .util_helpers import (
    is_streaming_ws_command,
    redacted_values_refusal,
    websocket_error_message,
)

logger = logging.getLogger(__name__)

#: Commands Core starts and never answers; sent without waiting for an answer.
#: Each takes no fields: Core would refuse one, and its refusal goes unread.
_NO_ANSWER_COMMANDS = frozenset({"zha/topology/update"})

_LIST_SUGGESTION = (
    "List the entry's commands with "
    "ha_get_integration(entry_id=..., include_ws_commands=True)"
)


def reject_ws_command_conflicts(
    entry_id: str | None, ws_command: str | None, **others: object
) -> None:
    """Reject a ws_command call without entry_id and ws_command, or with another mode."""
    problems = [
        f"a ws_command call needs {name}"
        for name, value in (("entry_id", entry_id), ("ws_command", ws_command))
        if value is None
    ]
    if given := [name for name, value in others.items() if value is not None]:
        problems.append(f"ws_command takes no {', '.join(given)}")
    if problems:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "; ".join(problems),
                context={"entry_id": entry_id, "ws_command": ws_command},
                suggestions=[
                    "Example: ha_set_integration(entry_id='abc123', "
                    "ws_command='knx/get_knx_project')"
                ],
            )
        )


async def attach_ws_commands(client: Any, resp: dict[str, Any]) -> None:
    """Add the entry's ``<domain>/`` commands with Core's request schemas."""
    domain = (resp.get("entry") or {}).get("domain")
    if is_component_domain(domain):
        resp.setdefault("warnings", []).append(
            "include_ws_commands was ignored: ha-mcp's own entries take no ws_command"
        )
        return
    listing = await list_ws_commands(client, domain)
    if listing["status"] != "available":
        resp.setdefault("warnings", []).append(
            f"ws_commands not listed: {listing['reason']}"
        )
        return
    resp["ws_commands"] = listing["commands"]
    if listing["warnings"]:
        resp.setdefault("warnings", []).extend(listing["warnings"])


async def list_ws_commands(client: Any, domain: Any) -> dict[str, Any]:
    """The bridge's listing of ``domain``'s commands; a failure is an
    ``unavailable`` listing, so it never discards the entry read.

    An available listing carries its rows' warnings once, under ``warnings``.
    """
    if not isinstance(domain, str):
        return {"status": "unavailable", "reason": "the entry carries no domain"}
    try:
        listing = await integration_commands(client, domain)
    except ToolError as err:
        # The bridge logged the cause's traceback.
        logger.warning("Listing %s's WebSocket commands failed", domain)
        return {"status": "unavailable", "reason": extract_tool_error_message(err)}
    if listing["status"] == "available":
        warnings: set[str] = set()
        for row in listing["commands"]:
            warnings.update(row.pop("warnings", []))
        listing["warnings"] = sorted(warnings)
    return listing


async def send_ws_command(
    client: Any, entry_id: str, command: str, data: dict[str, Any] | None
) -> dict[str, Any]:
    """Send one of the entry's own commands; Core validates it against its schema."""
    payload = data or {}
    context = {"entry_id": entry_id, "ws_command": command}
    if is_streaming_ws_command(command):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"ws_command '{command}' streams events or answers in two "
                "phases; only one-shot request/response commands are sent.",
                context=context,
            )
        )
    if command in _NO_ANSWER_COMMANDS and payload:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"ws_command '{command}' takes no data or device target",
                context=context,
            )
        )
    if payload.get("entry_id") and payload["entry_id"] != entry_id:
        # An empty one names no entry and is left to Core to refuse.
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"The data's entry_id '{payload['entry_id']}' differs from "
                f"entry_id '{entry_id}', the entry checked; a command that "
                "takes an entry_id would act on the data's",
                context=context,
                suggestions=["Drop entry_id from the data, or give the same one"],
            )
        )
    if refusal := redacted_values_refusal(payload):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                refusal.message,
                context=context,
                suggestions=refusal.suggestions,
            )
        )
    message = {**command_payload(command, payload), "_release_subscription": True}
    if command in _NO_ANSWER_COMMANDS:
        message["_wait_timeout"] = 0
    entry = await client.get_config_entry(entry_id)
    domain = entry.get("domain")
    refuse_component_entry(
        domain, action="send a WebSocket command to", entry_id=entry_id
    )
    if not command.startswith(f"{domain}/"):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"ws_command must be one of this {domain} entry's own "
                f"'{domain}/' commands",
                context=context,
                suggestions=[_LIST_SUGGESTION],
            )
        )
    guard_snapshot_route(ws_command=command, ws_params=payload)
    try:
        result = await client.send_websocket_message(message)
    except HomeAssistantCommandNotSent:
        raise
    except HomeAssistantConnectionError as lost:
        if command in _NO_ANSWER_COMMANDS and isinstance(
            lost.__cause__, HomeAssistantCommandTimeout
        ):
            return {
                "success": True,
                "entry_id": entry_id,
                "ws_command": command,
                "result": None,
                "warnings": [
                    f"Home Assistant does not answer {command}: it was sent, "
                    "but a refusal (such as a non-admin token) goes unseen"
                ],
            }
        # Sent, or possibly sent, with no answer back: the command may have run.
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"ws_command '{command}' got no answer from Home Assistant "
                f"({lost}); it may have been applied",
                context={**context, "status": ReconfigureStatus.APPLIED_BUT_UNVERIFIED},
                suggestions=[
                    "Do not retry automatically: a retry can repeat the change. "
                    "Check the integration's state first."
                ],
            )
        )
    if not result.get("success"):
        code = ws_failure_code(result)
        raise_tool_error(
            create_error_response(
                code,
                websocket_error_message(result.get("error", "Operation failed")),
                context={**context, "ha_error_code": result.get("error_code")},
                suggestions=[_LIST_SUGGESTION]
                if code is ErrorCode.VALIDATION_INVALID_PARAMETER
                or result.get("error_code") == "unknown_command"
                else None,
            )
        )
    return {
        "success": True,
        "entry_id": entry_id,
        "ws_command": command,
        "result": result.get("result"),
    }
