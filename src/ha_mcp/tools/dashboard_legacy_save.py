"""Legacy WebSocket save for dashboard configs."""

import asyncio
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantCommandNotSent
from ..errors import ErrorCode, create_error_response
from ..utils.dashboard_patch import apply_dashboard_patch
from .coercion import loads_if_json_container_str
from .component_advice import component_unusable_warning
from .component_api import component_supports, get_component_caps
from .dashboard_edit_errors import (
    raise_dashboard_edit_error,
    raise_dashboard_edit_unsent,
    raise_known_dashboard_save_rejection,
)
from .dashboard_list_checks import (
    patch_writes_inside_card,
    reject_malformed_card_lists,
    reject_malformed_dashboard_config,
    reject_malformed_patch_card_lists,
)
from .helpers import exception_to_structured_error, raise_tool_error


def apply_patch(
    current: dict[str, Any], patch: list[dict[str, Any]], url_path: str
) -> dict[str, Any]:
    """The config ``patch`` makes of ``current`` on this route, with the card
    checks this route always made: the cards the patch's values hold, and the
    patched config when the patch writes inside a card. Raises ``ValueError``
    for a patch that does not apply."""
    reject_malformed_patch_card_lists(patch, url_path)
    updated = apply_dashboard_patch(current, patch)
    if patch_writes_inside_card(patch):
        reject_malformed_card_lists(updated, url_path, source="patch")
    return updated


async def reject_malformed_replacement(client: Any, config: Any, url_path: str) -> None:
    """Before a replacement's first write (a create, a metadata update),
    refuse its malformed dashboard lists and, where no component will edit
    the dashboard, its malformed stack card lists, as this route always did."""
    reject_malformed_dashboard_config(config, url_path)
    try:
        parsed = loads_if_json_container_str(config)
    except ValueError:
        return  # Malformed JSON is reported by the tool's own config parse.
    if not isinstance(parsed, dict):
        return
    if getattr(client, "base_url", None) and getattr(client, "token", None):
        try:
            caps = await get_component_caps(client, strict=True)
        except ToolError:
            raise
        except Exception:  # noqa: BLE001 - the edit itself reports it
            return
        if component_supports(caps, "dashboard_edit"):
            return
    reject_malformed_card_lists(parsed, url_path)


async def cards_unchecked(client: Any, *warnings: str | None) -> list[str]:
    """``warnings`` and one that says a save took the no-component route: only
    the component's save reports what the frontend makes of each card."""
    try:
        caps = await get_component_caps(client)
    except ToolError:  # The save is done: its warning must not fail it.
        caps = None
    unchecked = component_unusable_warning(
        caps, "the frontend did not check the saved dashboard's cards"
    )
    return [*filter(None, warnings), unchecked]


async def save_dashboard_config(
    client: Any,
    url_path: str,
    config_dict: dict[str, Any],
    *,
    action: str = "set",
) -> None:
    """Save through the legacy API with a consistent outcome for every edit mode.
    A transformed config has its card lists checked first, as this route
    always did; a replacement has them checked before its first write
    (:func:`reject_malformed_replacement`), a patch where it is applied
    (:func:`apply_patch`)."""
    if action == "python_transform":
        reject_malformed_card_lists(config_dict, url_path, source="python_transform")
    config_save_data: dict[str, Any] = {
        "type": "lovelace/config/save",
        "config": config_dict,
    }
    # Core's default dashboard is addressed without a url_path.
    if url_path and url_path != "lovelace":
        config_save_data["url_path"] = url_path
    try:
        save_result = await client.send_websocket_message(config_save_data)
    except ToolError:
        raise
    except asyncio.CancelledError:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Dashboard write outcome unknown: save request was cancelled",
                suggestions=[
                    "Read the dashboard before retrying to check whether the save applied"
                ],
                context={
                    "action": action,
                    "url_path": url_path,
                    "reason": "write_outcome_unknown",
                    "write_committed": None,
                    "post_write_verified": False,
                },
            )
        )
    except HomeAssistantCommandNotSent as exc:
        raise_dashboard_edit_unsent(exc, url_path, action, "write_not_sent")
    except Exception as exc:  # noqa: BLE001
        exception_to_structured_error(
            exc,
            context={
                "action": action,
                "url_path": url_path,
                "write_committed": None,
                "reason": "write_outcome_unknown",
                "post_write_verified": False,
            },
            suggestions=[
                "Read the dashboard before retrying to check whether the save applied",
            ],
        )

    if isinstance(save_result, dict) and not save_result.get("success", True):
        raise_known_dashboard_save_rejection(save_result, url_path, action)
        error_msg = save_result.get("error", {})
        if isinstance(error_msg, dict):
            error_msg = error_msg.get("message", str(error_msg))
        # Core may update the live config before persistence raises. An
        # unrecognized error response cannot establish an unwritten edit.
        raise_dashboard_edit_error(
            url_path,
            "write_outcome_unknown",
            f"Failed to save {'transformed' if action == 'python_transform' else 'dashboard'} config: {error_msg}",
            None,
            action,
        )
