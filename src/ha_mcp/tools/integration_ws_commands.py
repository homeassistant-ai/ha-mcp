"""An integration's own ``<domain>/`` WebSocket commands, the API its panel uses.

Core registers each command with its request schema; the component's
``integration_commands`` bridge describes those schemas. Core validates every
call against its schema before the handler runs, so a call is sent as given
and Core's error message and code are returned. The bridge also calls a radio
integration's services, collects a command's events, and holds the confirm
lists and the refusals ha_call_service applies to commands and services.
"""

import logging
from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.service_identifiers import service_identifier_errors
from ..errors import ErrorCode, create_error_response, create_validation_error
from ..read_only import WS_READS
from .backup_access import guard_snapshot_route
from .config_entry_flow import is_component_domain, refuse_component_entry
from .core_contract import command_payload, integration_commands, transport_keys
from .helpers import (
    APPLIED_BUT_UNVERIFIED,
    extract_tool_error_message,
    raise_core_refusal,
    raise_tool_error,
    ws_failure_code,
)
from .util_helpers import (
    raw_ws_refusal,
    redacted_values_refusal,
    websocket_error_message,
)

logger = logging.getLogger(__name__)

#: Commands that run only with confirm=True (HA-MCP policy); the confirm
#: Fields of ha_manage_radio and ha_set_integration name their kinds.
CONFIRM_COMMANDS = frozenset(
    {
        "zwave_js/hard_reset_controller",
        "zwave_js/remove_failed_node",
        "zwave_js/remove_node",
        "zwave_js/replace_failed_node",
        "zwave_js/restore_nvm",
        "zwave_js/unprovision_smart_start_node",
        "zha/devices/unbind",
        "zha/group/remove",
        "zha/groups/unbind",
        "zha/network/backups/restore",
        "zha/network/change_channel",
        "matter/remove_matter_fabric",
        "thread/delete_dataset",
        "otbr/create_network",
        "otbr/set_channel",
        "otbr/set_network",
    }
)

#: Radio services that remove a device or write to one's clusters or groups;
#: ha_manage_radio runs them only with confirm=True, and ha_call_service
#: refuses them (HA-MCP policy).
CONFIRM_SERVICES = frozenset(
    {
        "zha.remove",
        "zha.set_zigbee_cluster_attribute",
        "zha.issue_zigbee_cluster_command",
        "zha.issue_zigbee_group_command",
    }
)

#: The Z-Wave JS prompt events Core forwards when an S2 inclusion needs the
#: security classes granted or the DSK confirmed, and how to answer each.
_S2_HINTS = {
    "grant security classes": (
        "The device waits for its S2 security classes: send "
        "zwave_js/grant_security_classes. The DSK prompt follows as an event: "
        "to collect it, run zwave_js/add_node again with listen (ws_listen in "
        "ha_set_integration) while you send the grant (it attaches to the "
        "running inclusion)."
    ),
    "validate dsk and enter pin": (
        "The device waits for its DSK: answer with zwave_js/validate_dsk_and_enter_pin."
    ),
}
_UNCONFIRMED_RELEASE = (
    "the release of {}'s subscription could not be confirmed: it may still be "
    "open, and events after the call were not collected"
)

_LIST_SUGGESTION = (
    "List the entry's commands with "
    "ha_get_integration(entry_id=..., include_ws_commands=True)"
)
_OWN_FABRIC_REFUSAL = (
    "fabric_index {} is Home Assistant's own fabric on this node; "
    "matter/remove_matter_fabric removes another controller's fabric. To "
    "detach the device from Home Assistant, delete it with ha_remove_device."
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
                    (
                        "Example: ha_set_integration(entry_id='abc123', "
                        "ws_command='knx/get_knx_project')"
                    )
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


def refuse_unconfirmed(command: str, confirm: bool, context: dict[str, Any]) -> None:
    """Refuse a command or service of the confirm lists without confirm=True."""
    if not confirm:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"{command} is destructive; pass confirm=True to proceed",
                context=context,
                suggestions=["Re-run with confirm=True once you intend the change"],
            )
        )


_NO_CONFIRM_HERE = "runs only with confirm=True, which ha_call_service does not take"


def _release_warnings(
    command: str, result: dict[str, Any], held_text: str
) -> list[str]:
    """Core's own warnings, dropped events, then whether the command's
    subscription was released."""
    warnings = list(result.get("warnings", []))
    if dropped := result.get("events_dropped"):
        warnings.append(
            f"{dropped} earlier events were dropped; the newest "
            f"{len(result['events'])} are kept"
        )
    held = result.get("held_subscription", False)
    if held is None:
        warnings.append(_UNCONFIRMED_RELEASE.format(command))
    elif held:
        warnings.append(held_text)
    return warnings


def released_command_warnings(command: str, result: dict[str, Any]) -> list[str]:
    """ha_call_service's warnings after it released a command's subscription."""
    return _release_warnings(
        command,
        result,
        f"{command} still held its subscription after its answer; it was "
        "closed, and any events it sent after that were not collected. An "
        "integration's own '<domain>/' command collects them through "
        "ha_manage_radio(listen=...) or ha_set_integration(ws_command=..., "
        "ws_listen=...); a trigger subscription is ha_eval_template(trigger=...)'s.",
    )


def refuse_raw_ws_data(command: str, params: dict[str, Any]) -> None:
    """Refuse transport-owned data keys, the confirm-gated commands and
    ``assist_pipeline/run``."""
    if reserved := transport_keys(params):
        raise_tool_error(
            create_validation_error(
                "data must not contain the reserved WebSocket envelope key(s) "
                f"{', '.join(sorted(reserved))}; the command type is set by "
                "ws_command, the message id and every '_' option by the "
                "transport.",
                parameter="data",
            )
        )
    if command in CONFIRM_COMMANDS:
        raise_tool_error(
            create_validation_error(
                f"ws_command '{command}' {_NO_CONFIRM_HERE}: use ha_manage_radio "
                "or ha_set_integration(entry_id=..., ws_command=...) with "
                "confirm=True.",
                parameter="ws_command",
            )
        )
    if command == "assist_pipeline/run":
        raise_tool_error(
            create_validation_error(
                "ws_command 'assist_pipeline/run' is refused: Core stops the "
                "run when its subscription is released, and ha_call_service "
                "releases it as soon as Core answers, before the run is done.",
                parameter="ws_command",
                suggestions=[
                    (
                        "Run a pipeline with ha_manage_pipeline("
                        "command='assist_pipeline/run', data=...), which holds the "
                        "run until it ends."
                    )
                ],
            )
        )


# WS commands that re-enter Home Assistant's service invocation. Through
# ha_call_service's ws_command they would bypass its service-mode guards (notably
# the reserved ha_mcp_tools domain block), so they are rejected; the refusal
# names the tools.
_WS_COMMAND_SERVICE_INVOKERS = frozenset({"call_service", "execute_script"})


def refuse_ws_command(command: str, params: dict[str, Any]) -> None:
    """Raise ha_call_service's refusal of ``command`` or of its data ``params``.

    ha_list_services asks with no data to tell which commands ha_call_service
    sends, so a refusal of the data itself only shows in the call.
    """
    if command.lower() in _WS_COMMAND_SERVICE_INVOKERS:
        raise_tool_error(
            create_validation_error(
                f"ws_command '{command}' invokes Home Assistant services and "
                "would bypass ha_call_service's safeguards. Use domain/service for "
                "a service call or ha_config_set_script(run_sequence) for actions.",
                parameter="ws_command",
            )
        )
    if command.lower().startswith("ha_mcp_tools/"):
        raise_tool_error(
            create_validation_error(
                "ha_call_service cannot invoke 'ha_mcp_tools/*' WebSocket "
                "commands. Use the dedicated ha-mcp tools instead.",
                parameter="ws_command",
            )
        )
    refuse_raw_ws_data(command, params)
    if refusal := raw_ws_refusal(command, params):
        raise_tool_error(
            create_validation_error(
                refusal.message,
                parameter=refusal.parameter,
                suggestions=refusal.suggestions,
            )
        )
    guard_snapshot_route(ws_command=command, ws_params=params)


def refuse_gated_service(domain: str, service: str) -> None:
    """Refuse a confirm-gated radio service in ha_call_service."""
    if f"{domain}.{service}" in CONFIRM_SERVICES:
        raise_tool_error(
            create_validation_error(
                f"{domain}.{service} {_NO_CONFIRM_HERE}: use ha_manage_radio("
                f"command='{domain}.{service}', confirm=True)",
                parameter="service",
            )
        )


async def send_ws_command(
    client: Any,
    entry_id: str,
    command: str,
    data: dict[str, Any] | None,
    *,
    listen: float = 0,
    timeout: float | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """Send one of the entry's own commands; Core validates it against its schema."""
    payload = data or {}
    context = {"entry_id": entry_id, "ws_command": command}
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
    out = await send_integration_command(
        client,
        command,
        payload,
        listen=listen,
        timeout=timeout,
        confirm=confirm,
        context=context,
    )
    return {"entry_id": entry_id, **out}


def _message(
    command: str, payload: dict[str, Any], confirm: bool, context: dict[str, Any]
) -> dict[str, Any]:
    """The message for a ``domain/command`` or a ``domain.service``, gated."""
    if "/" in command:
        guard_snapshot_route(ws_command=command, ws_params=payload)
        message = command_payload(command, payload)
    else:
        domain, _, service = command.partition(".")
        # Core lowercases a service name it does not find, which would pass a
        # mixed-case spelling around the exact-name confirm list.
        if errors := service_identifier_errors(
            domain, service, require_exact_case=True
        ):
            raise_tool_error(
                create_validation_error(
                    f"'{command}' is not a WebSocket command or a service: "
                    + ", ".join(f"{key} {reason}" for key, reason in errors.items()),
                    parameter="command",
                )
            )
        guard_snapshot_route(domain=domain, service=service)
        message = {
            "type": "call_service",
            "domain": domain,
            "service": service,
            "service_data": payload,
        }
    if command in CONFIRM_COMMANDS or command in CONFIRM_SERVICES:
        refuse_unconfirmed(command, confirm, context)
    return message


async def _refuse_own_matter_fabric(
    client: Any,
    payload: dict[str, Any],
    timeout: float | None,
    context: dict[str, Any],
) -> None:
    """Refuse removing Home Assistant's own fabric, read from the node's
    diagnostics as the Matter panel reads it; a failed read sends nothing."""
    if "device_id" not in payload or "fabric_index" not in payload:
        return  # Core refuses the removal's schema
    read: dict[str, Any] = {
        "type": "matter/node_diagnostics",
        "device_id": payload["device_id"],
    }
    if timeout is not None:
        read["_wait_timeout"] = timeout
    try:
        diagnostics = await client.send_websocket_message(read)
    except HomeAssistantCommandNotSent:
        raise
    except HomeAssistantConnectionError as lost:
        raise_tool_error(
            create_error_response(
                ErrorCode.TIMEOUT_OPERATION,
                f"matter/node_diagnostics got no answer ({lost}), so the fabric "
                "removal was not sent",
                context=context,
                suggestions=["Retry once the node answers again"],
            )
        )
    if not diagnostics.get("success"):
        raise_core_refusal(
            "matter/node_diagnostics failed, so the fabric removal was not sent",
            diagnostics,
            context,
        )
    active = (diagnostics.get("result") or {}).get("active_fabric_index")
    if not isinstance(active, int) or active < 1:
        # An unread fabric attribute reads as its default 0; fabric indices start at 1.
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "matter/node_diagnostics did not name Home Assistant's own "
                "fabric, so the fabric removal was not sent",
                context=context,
                suggestions=["Retry once the node has been interviewed"],
            )
        )
    if payload["fabric_index"] == active:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                _OWN_FABRIC_REFUSAL.format(active),
                context={**context, "active_fabric_index": active},
                suggestions=["Pass another controller's fabric_index"],
            )
        )


async def _returns_response(client: Any, domain: str, service: str) -> bool:
    """Whether Core's description of the service says it returns data."""
    services = (await client.send_websocket_message({"type": "get_services"})).get(
        "result"
    )
    return "response" in ((services or {}).get(domain) or {}).get(service, {})


def raise_unanswered(
    command: str,
    lost: Exception,
    *,
    read: bool,
    context: dict[str, Any],
    hint: str,
) -> NoReturn:
    """Sent, or possibly sent, with no answer back; ``hint`` is the
    suggestion after the one not to retry."""
    if read:
        raise_tool_error(
            create_error_response(
                ErrorCode.TIMEOUT_OPERATION,
                f"'{command}' got no answer from Home Assistant ({lost}); it "
                "only reads, so nothing changed",
                context=context,
                suggestions=["Retry once the device or integration answers again"],
            )
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            f"'{command}' got no answer from Home Assistant ({lost}); it may "
            "have been applied",
            context={**context, "status": APPLIED_BUT_UNVERIFIED},
            suggestions=[
                (
                    "Do not retry automatically: a retry can repeat the change. "
                    "Check the integration's state first."
                ),
                hint,
            ],
        )
    )


def _event_warnings(command: str, result: dict[str, Any], listen: float) -> list[str]:
    """The reply's warnings: events it does not carry, and how to answer the
    S2 prompts it does carry."""
    warnings = _release_warnings(
        command,
        result,
        f"{command} still held its subscription when the {listen:g} s "
        "listen window ended; any events after that were not collected"
        if listen
        else f"{command} still held its subscription after its answer; any "
        "events it sent after that were not collected. Pass listen=<seconds> "
        "(ws_listen in ha_set_integration) to collect them",
    )
    prompts = {
        event.get("event")
        for event in result.get("events", [])
        if isinstance(event, dict)
    }
    warnings += [hint for event, hint in _S2_HINTS.items() if event in prompts]
    return warnings


async def _refusal_suggestions(
    code: ErrorCode,
    result: dict[str, Any],
    list_suggestion: str,
    where_to_look: Callable[[], Awaitable[list[str]]] | None,
) -> list[str] | None:
    """The suggestions for a command Core refused, None for the error code's own."""
    bad_request = (
        code is ErrorCode.VALIDATION_INVALID_PARAMETER
        or result.get("error_code") == "unknown_command"
    )
    not_found = code in (ErrorCode.RESOURCE_NOT_FOUND, ErrorCode.SERVICE_NOT_FOUND)
    if where_to_look and (bad_request or not_found):
        return await where_to_look()
    return [list_suggestion] if bad_request else None


async def send_integration_command(
    client: Any,
    command: str,
    payload: dict[str, Any],
    *,
    listen: float = 0,
    timeout: float | None = None,
    confirm: bool = False,
    context: dict[str, Any],
    list_suggestion: str = _LIST_SUGGESTION,
    where_to_look: Callable[[], Awaitable[list[str]]] | None = None,
) -> dict[str, Any]:
    """Send an integration's own command, collect its events, then release it.

    A ``domain.service`` is called with ``payload`` as its service data, asking
    for its response when Core describes one. The caller has checked
    that the command belongs to the integration. ``timeout`` is how many
    seconds to wait for Core's answer (the client's default when None). A read
    (``WS_READS``) that gets no answer changed nothing, so it is safe to
    retry. ``list_suggestion`` is the suggestion on Core's schema or
    unknown-command refusal: the caller's own listing. ``where_to_look`` reads
    the suggestions for those and for a not-found refusal instead.
    """
    if refusal := redacted_values_refusal(payload):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                refusal.message,
                context=context,
                suggestions=refusal.suggestions,
            )
        )
    message = _message(command, payload, confirm, context)
    if command == "matter/remove_matter_fabric":
        await _refuse_own_matter_fabric(client, payload, timeout, context)
    if message["type"] == "call_service" and await _returns_response(
        client, message["domain"], message["service"]
    ):
        # Core refuses a service that only returns data unless asked for it.
        message["return_response"] = True
    if timeout is not None:
        message["_wait_timeout"] = timeout
    # A service call opens no subscription to release.
    collect = "/" in command
    try:
        result = await client.send_websocket_message(
            message, listen=listen if collect else None
        )
    except HomeAssistantCommandNotSent:
        raise
    except HomeAssistantConnectionError as lost:
        raise_unanswered(
            command,
            lost,
            read=command in WS_READS,
            context=context,
            hint=(
                "A command that answers once its work is done needs a longer "
                "wait: pass timeout=<seconds> (ws_timeout in ha_set_integration)"
            ),
        )
    if not result.get("success"):
        code = ws_failure_code(result)
        raise_tool_error(
            create_error_response(
                code,
                websocket_error_message(result.get("error", "Operation failed")),
                context={**context, "ha_error_code": result.get("error_code")},
                suggestions=await _refusal_suggestions(
                    code, result, list_suggestion, where_to_look
                ),
            )
        )
    out: dict[str, Any] = {
        "success": True,
        "ws_command": command,
        "result": result.get("result"),
    }
    if collect and (listen or result.get("events")):
        out["events"] = result.get("events", [])
    if collect and (warnings := _event_warnings(command, result, listen)):
        out["warnings"] = warnings
    return out
