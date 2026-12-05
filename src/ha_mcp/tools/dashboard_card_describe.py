"""Describe Lovelace card types from Home Assistant's own frontend (issue #2632).

The ``ha_mcp_tools`` component reads each card editor's form from the frontend
Home Assistant serves; its answer is returned as the frontend defines the form.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ..client.websocket_client import get_websocket_client
from ..errors import ErrorCode, create_error_response
from .component_api import (
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .helpers import exception_to_structured_error, raise_tool_error

WS_DASHBOARD_CARDS = "ha_mcp_tools/dashboard_cards"


def _raise_describe_error(result: dict[str, Any], card_type: str | None) -> NoReturn:
    """Map the component's describe error to a tool error."""
    error = result.get("error")
    if error == "describe_timeout":
        raise_tool_error(
            create_error_response(
                ErrorCode.TIMEOUT_OPERATION,
                "Describing this card took longer than Home Assistant's command budget.",
                suggestions=["Retry; a loaded index usually answers within a second"],
                context={"action": "describe", "card_type": card_type},
            )
        )
    if error == "definitions_loading":
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Home Assistant is still indexing the installed frontend's card "
                "definitions (the first describe after a Home Assistant start; a "
                "slow board can take minutes). Retry shortly.",
                suggestions=[
                    "Retry in a minute; the index is kept until the next restart"
                ],
                context={"action": "describe", "card_type": card_type},
            )
        )
    if error in ("custom_cards_loading", "custom_card_not_inspected"):
        status = result.get("custom_status", {})
        loading = error == "custom_cards_loading"
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Custom card inspection is still loading; retry shortly."
                if loading
                else "This custom card could not be inspected from dashboard resources.",
                suggestions=["Retry after resource loading finishes"]
                if loading
                else [
                    "Check the resource inspection status and type spelling",
                    "Cards loaded through extra JavaScript may work in the browser without appearing in dashboard resources",
                ],
                context={
                    "action": "describe",
                    "card_type": card_type,
                    "custom_status": status,
                },
            )
        )
    if error == "unknown_card_type":
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"'{card_type}' is not a known card type.",
                suggestions=[
                    "Use one of: " + ", ".join(result.get("card_types", [])),
                ],
                context={"action": "describe", "card_type": card_type},
            )
        )
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            "Home Assistant's card definitions are unavailable.",
            details=str(error),
            suggestions=[
                "Use ha_get_skill_guide(file='references/dashboard-cards.md') for static card guidance"
            ],
            context={"action": "describe", "card_type": card_type},
        )
    )


async def describe_card_response(client: Any, card_type: str | None) -> dict[str, Any]:
    """The component's answer: the card type list, or one card type's editor
    form as the installed frontend defines it."""
    card_type = card_type or None
    caps = await get_component_caps(client)
    if not component_supports(caps, "dashboard_cards"):
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_NOT_INSTALLED,
                "Describing card types needs the ha_mcp_tools custom component "
                "with dashboard card support.",
                suggestions=[
                    "Install or update the HA-MCP integration through the Marketplace",
                    "Restart Home Assistant after the update completes",
                ],
                context={"action": "describe", "card_type": card_type},
            )
        )
    try:
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
        kwargs = {"card_type": card_type} if card_type else {}
        raw = await ws.send_command(WS_DASHBOARD_CARDS, **kwargs)
    except Exception as exc:  # noqa: BLE001
        if is_unknown_command(exc):
            invalidate_caps(client)
        exception_to_structured_error(
            exc, context={"action": "describe", "card_type": card_type}
        )
    result = raw.get("result") if isinstance(raw, dict) else None
    if not isinstance(result, dict):
        result = {}
    if result.get("success") is not True:
        _raise_describe_error(result, card_type)
    if card_type is not None and result.get("fields") is None:
        result["note"] = " ".join(
            filter(None, (result.get("note"), _no_fields_note(card_type)))
        )
    return result


def _no_fields_note(card_type: str) -> str:
    if card_type.startswith("custom:"):
        return "The custom card's editor fields could not be inspected; the card may still work in the browser."
    note = "No inspectable field form was found for this card."
    if card_type in {"grid", "horizontal-stack", "vertical-stack", "conditional"}:
        note += " This card nests other cards under cards or card."
    return note
