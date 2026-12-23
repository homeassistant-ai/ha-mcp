"""Optional access to the running Core's request contracts, never local replicas."""

import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.websocket_client import get_websocket_client
from ..errors import ErrorCode, create_error_response
from ..visibility.model import VisibilityWire
from .component_advice import component_unusable_warning, failed_component_remedies
from .component_api import (
    _fallback_allowed,
    component_failed,
    component_probe_auth_kind,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .helpers import (
    extract_structured_error_reason,
    ha_error_code_field,
    raise_tool_error,
)

logger = logging.getLogger(__name__)


async def include_core_contract(
    client: Any, result: dict[str, Any], command: str
) -> None:
    """Attach optional discovery without discarding an otherwise successful read."""
    try:
        contract = dict(await core_contract(client, command))
    except ToolError as exc:
        contract = {
            "status": "unavailable",
            "reason": extract_structured_error_reason(exc) or str(exc),
        }
    warnings = contract.pop("warnings", [])
    if contract.get("status") == "unavailable":
        warnings.append(contract["reason"])
    if warnings:
        result.setdefault("warnings", []).extend(warnings)
    result["core_contract"] = contract


async def core_contract(
    client: Any, command: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Describe or validate without dispatching; absence is explicitly unvalidated."""
    params: dict[str, Any] = {"command": command}
    if payload is not None:
        params["payload"] = payload
    return await _contract_bridge(
        client, "core_contract", params, "Core contract discovery/validation"
    )


async def integration_commands(client: Any, domain: str | None) -> dict[str, Any]:
    """List ``domain``'s own WebSocket commands, or every registered command
    when ``domain`` is None, with their request schemas."""
    return await _contract_bridge(
        client,
        "integration_commands",
        {} if domain is None else {"domain": domain},
        "the listing of registered WebSocket commands"
        if domain is None
        else "the listing of an integration's own WebSocket commands",
    )


async def llm_tools(client: Any, **only: Any) -> dict[str, Any]:
    """The tools of Core's LLM APIs, other than ha-mcp's own, without calling
    one. ``api`` leaves one API, with its instructions; ``build=False`` names
    the APIs without their tools."""
    return await _contract_bridge(
        client, "llm_tools", only, "the listing of LLM API tools", absent_note=""
    )


def available(listing: dict[str, Any]) -> dict[str, Any]:
    """A bridge listing, or the error saying it needs the component."""
    if listing["status"] != "available":
        raise_tool_error(
            create_error_response(ErrorCode.COMPONENT_NOT_INSTALLED, listing["reason"])
        )
    return listing


async def energy_suggestions(client: Any) -> dict[str, Any]:
    """The meters Settings > Energy suggests, computed by the installed frontend."""
    return await _contract_bridge(
        client,
        "energy_suggestions",
        {},
        "the energy meter suggestions of Settings > Energy",
        absent_note="",
    )


async def overview_insights(
    client: Any, visibility: VisibilityWire | None
) -> dict[str, Any]:
    """The overview's ai_insights and Home summaries, from the installed
    frontend, without the entities the ``visibility`` wire hides."""
    return await _contract_bridge(
        client,
        "overview_insights",
        {"visibility": visibility} if visibility else {},
        "the frontend's answer for ai_insights and home_summaries",
        absent_note="",
    )


async def statistics_issues(client: Any, issue_ids: list[str]) -> dict[str, Any]:
    """For Core's sensor statistics repairs among ``issue_ids``, the Statistics
    tab's issue text and the title, text and fixes of the frontend's statistics
    dialog."""
    return await _contract_bridge(
        client,
        "statistics_issues",
        {"issue_ids": issue_ids},
        "the frontend's text and fixes for statistics repairs",
        absent_note="",
    )


async def _contract_bridge(
    client: Any,
    command: str,
    params: dict[str, Any],
    feature: str,
    absent_note: str = "Core still validates actual requests.",
) -> dict[str, Any]:
    """Ask the component's ``command`` bridge; ``feature`` names it in
    the reason and error texts."""
    unavailable = {"status": "unavailable", "reason": ""}
    try:
        caps = await get_component_caps(client, strict=True)
        unavailable["reason"] = (
            component_unusable_warning(caps, f"{feature} is unavailable")
            + f" {absent_note}"
        ).rstrip()
        if not component_supports(caps):
            return unavailable
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        response = await ws.send_command(f"ha_mcp_tools/{command}", **params)
        result = response.get("result")
        if isinstance(result, dict) and result.get("status") in (
            "available",
            "validated",
            "unavailable",
        ):
            return result
        component_failed(f"ha_mcp_tools/{command}", "malformed response")
        return unavailable
    except ToolError:
        raise
    except Exception as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
            component_failed(f"ha_mcp_tools/{command}", str(exc), exc)
            return unavailable
        if unavailable["reason"] and _fallback_allowed():
            component_failed(f"ha_mcp_tools/{command}", str(exc), exc)
            unavailable["reason"] = f"{feature} failed: {exc}. {absent_note}".rstrip()
            return unavailable
        logger.warning("%s failed", feature, exc_info=True)
        advice = (
            "The component serves administrators only."
            if component_probe_auth_kind(client) == "permission"
            else " ".join(failed_component_remedies())
        )
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"Could not obtain {feature}: {exc}. {advice}",
                context={
                    **{k: v for k, v in params.items() if k != "payload"},
                    **ha_error_code_field(getattr(exc, "code", None)),
                },
            )
        )
        return {}  # unreachable


def transport_keys(payload: dict[str, Any]) -> set[str]:
    """The payload keys the WebSocket transport owns.

    ``id`` and ``type`` are the envelope. ``_wait_timeout`` is a client option,
    and every key starting with ``_`` is reserved for such options (Home
    Assistant's fields never start with one).
    """
    return {k for k in payload if k in ("id", "type") or k.startswith("_")}


def command_payload(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Preserve every payload field while preventing command-envelope injection."""
    if transport_keys(payload):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_FAILED,
                "id, type and keys starting with '_' are reserved WebSocket "
                "transport fields",
            )
        )
    return {"type": command, **payload}


async def validate_energy_proposal(
    client: Any, config: dict[str, Any]
) -> dict[str, Any]:
    """Validate the whole submitted payload with the same schema Core will save."""
    command_payload("energy/save_prefs", config)
    result = await core_contract(client, "energy/save_prefs", config)
    if result.get("status") == "validated" and result.get("valid") is not True:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_FAILED,
                "Home Assistant Core rejected the proposed energy preferences",
                context={"proposal_validation": result},
            )
        )
    return result


def merge_core_options(
    params: dict[str, Any], options: dict[str, Any] | None
) -> dict[str, Any]:
    """Pass native options through while retaining the tool's bounded query envelope."""
    if not options:
        return params
    reserved = set(params) | {"id", "type"}
    if overlap := reserved.intersection(options):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Use the tool parameters for protected query fields",
                context={"protected_fields": sorted(overlap)},
            )
        )
    return {**params, **options}
