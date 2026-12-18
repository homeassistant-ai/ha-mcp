"""What a failed dashboard read or lookup means.

Core answers ``config_not_found`` for two causes
(``homeassistant/components/lovelace/websocket.py``, ``_handle_errors``): an
identifier it does not know ("Unknown config specified: <url_path>") and a
dashboard it holds but has no config for ("No config found."), which the
frontend shows as its generated default view. The second comes from Core's
``ConfigNotFound`` (``lovelace/dashboard.py``): a storage dashboard with nothing
saved, a YAML dashboard whose file is missing, or any storage dashboard in
recovery mode. The code alone cannot tell the causes apart, so under that code
the message does (``error_wording``). If HA rewords either string, the lazy
resolve stops firing and an empty dashboard reads as a failure.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..error_wording import dashboard_has_no_config, dashboard_unknown
from ..errors import ErrorCode, create_error_response, get_error_code, get_error_message
from .helpers import (
    extract_tool_error_message,
    raise_tool_error,
    tool_error_ha_code,
    ws_failure_code,
)
from .no_component import no_component_only

CONFIG_NOT_FOUND_CODE = "config_not_found"
DASHBOARD_FETCH_FAILED_PREFIX = "Dashboard fetch failed: "

NO_STORED_CONFIG_NOTE = (
    "Home Assistant has no config for this dashboard (a storage dashboard with "
    "nothing saved yet, a YAML dashboard whose file is missing, or recovery "
    "mode), so the frontend shows its generated default view."
)


def is_unknown_dashboard(error_msg: str) -> bool:
    """Whether Core rejected the identifier itself (the lazy-resolve trigger)."""
    return dashboard_unknown(error_msg)


def config_not_found(reply: dict[str, Any]) -> bool:
    """Read the native code from a flattened or raw Core reply."""
    return (reply.get("error_code") or get_error_code(reply)) == CONFIG_NOT_FOUND_CODE


def no_stored_config(reply: dict[str, Any]) -> bool:
    """Only differentiate the two causes once Core reports config_not_found."""
    return config_not_found(reply) and dashboard_has_no_config(get_error_message(reply))


def is_no_stored_config_error(exc: ToolError) -> bool:
    """Whether ``_get_dashboard_config_internal``'s ToolError means no config."""
    if tool_error_ha_code(exc) != CONFIG_NOT_FOUND_CODE:
        return False
    message = extract_tool_error_message(exc).removeprefix(
        DASHBOARD_FETCH_FAILED_PREFIX
    )
    return dashboard_has_no_config(message)


def read_failure_code(reply: dict[str, Any]) -> ErrorCode:
    """RESOURCE_NOT_FOUND when Core names the identifier unknown (call after the
    lazy resolve); otherwise SERVICE_CALL_FAILED."""
    if config_not_found(reply) and is_unknown_dashboard(get_error_message(reply) or ""):
        return ErrorCode.RESOURCE_NOT_FOUND
    return ErrorCode.SERVICE_CALL_FAILED


@no_component_only
def raise_registry_read_error(*, action: str, url_path: str) -> NoReturn:
    """Raise the shared user-facing error for an unreadable dashboard registry.

    Only ``fetch_dashboards_list``'s no-component read answers without a list.
    """
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            "Failed to read the Home Assistant dashboard registry",
            suggestions=[
                "Retry the operation",
                "Check the Home Assistant connection and logs",
                "Use ha_config_get_dashboard(list_only=True) to verify registry access",
            ],
            context={"action": action, "url_path": url_path},
        )
    )


DASHBOARD_LIST_SUGGESTION = (
    "Use ha_config_get_dashboard(list_only=True) to see available dashboards"
)


def raise_unresolved_delete(
    url_path: str, dashboards: list[dict[str, Any]]
) -> NoReturn:
    """Raise the delete error for an identifier Core lists no dashboard under."""
    available_ids = [d.get("url_path") for d in dashboards[:10] if d.get("url_path")]
    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"Dashboard '{url_path}' not found",
            details=f"No dashboard found with URL path or internal ID '{url_path}'.",
            suggestions=[DASHBOARD_LIST_SUGGESTION],
            context={
                "action": "delete",
                "url_path": url_path,
                "available_dashboard_ids": available_ids,
            },
        )
    )


async def raise_delete_refusal(
    client: Any,
    url_path: str,
    response: dict[str, Any],
    listed: dict[str, Any] | None,
) -> NoReturn:
    """Raise Core's refusal of a dashboard delete. ``listed`` is the row Core
    lists for ``url_path`` without a collection id: its ``mode`` says how the
    dashboard is defined, so the refusal points to its YAML entry, in the file
    Core's loader read it from."""
    from .tools_yaml_read import _find_yaml_key_files

    context: dict[str, Any] = {"action": "delete", "url_path": url_path}
    suggestions = [DASHBOARD_LIST_SUGGESTION]
    if listed is not None:
        context["mode"] = listed.get("mode")
        yaml_path = f"lovelace.dashboards.{url_path}"
        found = await _find_yaml_key_files(client, "*", yaml_path)
        declared = found[0] if found else "configuration.yaml"
        suggestions.insert(
            0,
            f"Home Assistant lists '{url_path}' with mode '{listed.get('mode')}': "
            f"remove its entry with ha_config_set_yaml(file='{declared}', "
            f"yaml_path='{yaml_path}', action='remove')",
        )
    raise_tool_error(
        create_error_response(
            ws_failure_code(response),
            f"Failed to delete dashboard: {response.get('error')}",
            suggestions=suggestions,
            context=context,
        )
    )
