"""An integration's own ``<domain>/`` WebSocket commands, the API its panel uses.

Core registers each command with its request schema; the component's
``integration_commands`` bridge describes those schemas. Core validates every
call against its schema before the handler runs, so a call is sent as given
and Core's error message and code are returned. The bridge also calls a radio
integration's services, collects a command's events, and holds the confirm
lists and the refusals ha_call_service applies to commands and services.
"""

import logging
from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..client.service_identifiers import service_identifier_errors
from ..errors import ErrorCode, create_error_response, create_validation_error
from ..read_only import RADIO_READS
from .backup_access import guard_snapshot_route
from .config_entry_flow import is_component_domain, refuse_component_entry
from .config_entry_flow_errors import ReconfigureStatus
from .core_contract import command_payload, integration_commands, transport_keys
from .helpers import extract_tool_error_message, raise_tool_error, ws_failure_code
from .util_helpers import redacted_values_refusal, websocket_error_message

logger = logging.getLogger(__name__)

#: Commands Core starts and never answers. A refusal (schema, admin, entry not
#: loaded) comes back at once, so they get a short wait; silence is success.
_NO_ANSWER_COMMANDS = frozenset({"zha/topology/update"})
_NO_ANSWER_WAIT = 3.0

#: Commands Core answers only once the work is done, given a longer wait than
#: the client's default (HA-MCP policy). Their events all come before the
#: answer, so a held subscription drops nothing.
_LATE_ANSWER_COMMANDS = frozenset(
    {
        "matter/commission",
        "matter/commission_on_network",
        "zwave_js/backup_nvm",
        "zwave_js/restore_nvm",
    }
)
_LATE_ANSWER_WAIT = 300.0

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

#: Inclusions whose S2 prompts arrive as events, and the data fields that
#: include a device with a pre-shared S2 credential instead (Core's names).
_S2_PROMPTING_COMMANDS = frozenset(
    {"zwave_js/add_node", "zwave_js/replace_failed_node"}
)
_S2_PROVISIONING_FIELDS = frozenset(
    {"planned_provisioning_entry", "qr_provisioning_information", "qr_code_string"}
)
_S2_HINT = (
    "An S2 device asks for its security classes, then its DSK, through events. "
    "Run this command with listen to collect the grant prompt; while the "
    "inclusion waits, run it again with listen (it attaches to the running "
    "inclusion) and send zwave_js/grant_security_classes, so the second call "
    "collects the DSK prompt; answer that with "
    "zwave_js/validate_dsk_and_enter_pin. Or include the device with a "
    "pre-shared credential: planned_provisioning_entry, "
    "qr_provisioning_information or qr_code_string in data, or "
    "zwave_js/provision_smart_start_node"
)
_UNCONFIRMED_RELEASE = (
    "the release of {}'s subscription could not be confirmed: it may still be "
    "open, and events after the call were not collected"
)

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


def held_subscription_warning(command: str, result: dict[str, Any]) -> str | None:
    """ha_call_service's warning after it released a command's subscription."""
    held = result.get("held_subscription", False)
    if held is None:
        return _UNCONFIRMED_RELEASE.format(command)
    if held:
        return (
            f"{command} sends events, which this tool does not collect; the "
            "subscription was closed. ha_manage_radio and "
            "ha_set_integration(ws_command=...) collect an integration "
            "command's events with a listen window."
        )
    return None


def refuse_raw_ws_data(command: str, params: dict[str, Any]) -> None:
    """Refuse transport-owned data keys and the confirm-gated commands."""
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
        client, command, payload, listen=listen, confirm=confirm, context=context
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
    if command in _NO_ANSWER_COMMANDS:
        message["_wait_timeout"] = _NO_ANSWER_WAIT
    elif command in _LATE_ANSWER_COMMANDS:
        message["_wait_timeout"] = _LATE_ANSWER_WAIT
    return message


async def _returns_response(client: Any, domain: str, service: str) -> bool:
    """Whether Core's description of the service says it returns data."""
    services = (await client.send_websocket_message({"type": "get_services"})).get(
        "result"
    )
    return "response" in ((services or {}).get(domain) or {}).get(service, {})


def _raise_unanswered(
    command: str, lost: Exception, read: bool, context: dict[str, Any]
) -> NoReturn:
    """Sent, or possibly sent, with no answer back."""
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
            context={**context, "status": ReconfigureStatus.APPLIED_BUT_UNVERIFIED},
            suggestions=[
                "Do not retry automatically: a retry can repeat the change. "
                "Check the integration's state first."
            ],
        )
    )


def _event_warnings(
    command: str, payload: dict[str, Any], result: dict[str, Any], listen: float
) -> list[str]:
    """What the reply should say about events it does not carry."""
    warnings = []
    if dropped := result.get("events_dropped"):
        warnings.append(
            f"{dropped} earlier events were dropped; the newest "
            f"{len(result['events'])} are kept"
        )
    held = result.get("held_subscription", False)
    if held is None:
        warnings.append(_UNCONFIRMED_RELEASE.format(command))
    elif held and command not in _LATE_ANSWER_COMMANDS:
        warnings.append(
            f"{command} still held its subscription when the {listen:g} s "
            "listen window ended; events after that were not collected"
            if listen
            else f"{command} also sends events after its answer, and none of "
            "those were collected; pass listen=<seconds> (ws_listen in "
            "ha_set_integration) to collect them"
        )
    if (
        command in _S2_PROMPTING_COMMANDS
        and not _S2_PROVISIONING_FIELDS & payload.keys()
    ):
        warnings.append(_S2_HINT)
    return warnings


async def send_integration_command(
    client: Any,
    command: str,
    payload: dict[str, Any],
    *,
    listen: float = 0,
    confirm: bool = False,
    context: dict[str, Any],
) -> dict[str, Any]:
    """Send an integration's own command, collect its events, then release it.

    A ``domain.service`` is called with ``payload`` as its service data, asking
    for its response when Core describes one. The caller has checked
    that the command belongs to the integration. A read (``RADIO_READS``) that
    gets no answer changed nothing, so it is safe to retry.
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
    if message["type"] == "call_service" and await _returns_response(
        client, message["domain"], message["service"]
    ):
        # Core refuses a service that only returns data unless asked for it.
        message["return_response"] = True
    no_answer = command in _NO_ANSWER_COMMANDS
    # A service call or a no-answer command opens no subscription to release.
    collect = "/" in command and not no_answer
    try:
        result = await client.send_websocket_message(
            message, listen=listen if collect else None, unanswered=no_answer
        )
    except HomeAssistantCommandNotSent:
        raise
    except HomeAssistantConnectionError as lost:
        if no_answer and isinstance(lost.__cause__, HomeAssistantCommandTimeout):
            return {
                "success": True,
                "ws_command": command,
                "result": None,
                "warnings": [
                    f"Home Assistant does not answer {command}; it raised no "
                    f"error within {_NO_ANSWER_WAIT:g} s. The outcome is "
                    "unverified; a later refusal is not reported."
                ],
            }
        _raise_unanswered(command, lost, command in RADIO_READS, context)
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
    out: dict[str, Any] = {
        "success": True,
        "ws_command": command,
        "result": result.get("result"),
    }
    if collect and (listen or result.get("events")):
        out["events"] = result.get("events", [])
    if collect and (warnings := _event_warnings(command, payload, result, listen)):
        out["warnings"] = warnings
    return out
