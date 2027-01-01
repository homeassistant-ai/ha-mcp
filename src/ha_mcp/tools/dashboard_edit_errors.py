"""Consistent failure codes and recovery guidance for dashboard edit backends."""

from __future__ import annotations

from typing import NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantAuthError,
    HomeAssistantCommandError,
)
from ..error_wording import (
    dashboard_save_in_recovery_mode,
    dashboard_save_not_supported,
)
from ..errors import ErrorCode, create_error_response
from .dashboard_read_errors import CONFIG_NOT_FOUND_CODE
from .helpers import (
    exception_to_structured_error,
    extract_tool_error_message,
    raise_tool_error,
    tool_error_ha_code,
)

_MODE_SUGGESTIONS = [
    "Use a storage-mode dashboard created through the Home Assistant UI or API",
    "For a YAML dashboard, edit its dashboard YAML file directly",
]
_EDIT_SUGGESTIONS = {
    "yaml_not_supported": _MODE_SUGGESTIONS,
    "unsupported_mode": _MODE_SUGGESTIONS,
    "unauthorized": [
        "Connect using a Home Assistant admin session to edit dashboards",
        "Check the permissions of the Home Assistant user behind this session",
    ],
    "invalid_format": [
        "Check the dashboard edit parameters against the reported schema error",
        "Check that HA-MCP and the custom component support the same command format",
    ],
    "strategy_conversion": [
        (
            "This is Home Assistant's own notice. Show it to the user; once "
            "they accept, repeat the call with take_control=True"
        ),
        "Keep a strategy configuration when updating this dashboard",
    ],
    "frontend_indexing": ["Nothing was changed. Ask again in a minute"],
    # The route without the component, which cannot read that notice.
    "strategy_needs_component": [
        "Use 'Take Control' in the Home Assistant interface to convert it",
        "Keep a strategy configuration when updating this dashboard",
    ],
    "not_found": [
        "Verify the dashboard URL with ha_config_get_dashboard(list_only=True)",
        "Use the 'config' parameter to create a dashboard or initialize its saved config",
    ],
    "validation_failed": [
        "Correct the config or patch according to the validation error",
        "For patch operations, check the JSON Pointer paths and operation values",
    ],
    "conflict": [
        "Read the dashboard again with ha_config_get_dashboard",
        "Use its fresh config_hash and rebase the edit on the current config",
    ],
    "view_conflict": [
        "Read the view again with ha_config_get_dashboard(view_index=...)",
        "Use its fresh config_version and rebase the edit on the current view",
    ],
    "view_index_needed": [
        "Pass view_index with config_version to replace, transform or delete that view",
        "To add a view, pass view_action='save' and config without config_version",
    ],
    "view_not_read": [
        "Read the current views with ha_config_get_dashboard(view_index=...)",
        (
            "On Home Assistant older than 2027.1 one view cannot be edited: edit "
            "the whole dashboard with its config_hash instead"
        ),
    ],
    "view_tools_missing": [
        "Editing one view needs Home Assistant 2027.1 or newer",
        "Edit the whole dashboard with its config_hash instead",
    ],
    "core_refused": [
        "Read the current views with ha_config_get_dashboard(view_index=...)",
        (
            "Home Assistant's 'view' is view_index and its 'view_config' is config, "
            "or python_transform with a view_index; an edit of one view takes no "
            "patch"
        ),
        (
            "If Home Assistant takes no view edits for this dashboard, edit the "
            "whole dashboard with its config_hash instead"
        ),
    ],
    "recovery_mode": [
        "Resolve Home Assistant recovery mode before retrying the dashboard edit",
    ],
    "write_not_sent": [
        "Reconnect to Home Assistant, then retry the dashboard config edit",
        "The config write was not sent; its edit parameters can be reused",
    ],
    "write_outcome_unknown": [
        "Read the dashboard with ha_config_get_dashboard before retrying",
        "Use its fresh config_hash and check whether the requested changes already applied",
    ],
}


def raise_dashboard_edit_error(
    url_path: str | None,
    code: str,
    message: str,
    write_committed: bool | None,
    action: str,
    *,
    hash_supplied: bool = False,
) -> NoReturn:
    """Preserve the operation and outcome while suggesting a relevant next step."""
    error_code = {
        "validation_failed": ErrorCode.VALIDATION_FAILED,
        "yaml_not_supported": ErrorCode.VALIDATION_FAILED,
        "unsupported_mode": ErrorCode.VALIDATION_FAILED,
        "strategy_conversion": ErrorCode.VALIDATION_FAILED,
        "strategy_needs_component": ErrorCode.VALIDATION_FAILED,
        "frontend_indexing": ErrorCode.TIMEOUT_OPERATION,
        "not_found": ErrorCode.RESOURCE_NOT_FOUND,
        "unauthorized": ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
        "invalid_format": ErrorCode.VALIDATION_FAILED,
        "write_not_sent": ErrorCode.CONNECTION_FAILED,
        "core_refused": ErrorCode.VALIDATION_FAILED,
        "view_tools_missing": ErrorCode.VALIDATION_FAILED,
        "view_index_needed": ErrorCode.VALIDATION_FAILED,
        "view_not_read": ErrorCode.RESOURCE_NOT_FOUND,
    }.get(code, ErrorCode.SERVICE_CALL_FAILED)
    suggestions = _EDIT_SUGGESTIONS.get(
        code,
        [
            "Check the Home Assistant connection and this session's permissions",
            "Check Home Assistant logs for the reported error before retrying",
        ],
    )
    if code == "conflict" and action == "set" and hash_supplied:
        suggestions = [
            *suggestions,
            "To overwrite deliberately, omit config_hash and pass force_replace=true",
        ]
    if code == "write_outcome_unknown":
        message = f"Dashboard write outcome unknown: {message}"
    raise_tool_error(
        create_error_response(
            error_code,
            message,
            suggestions=suggestions,
            context={
                "action": action,
                "url_path": url_path,
                "reason": code,
                "write_committed": write_committed,
                "post_write_verified": False,
            },
        )
    )


def raise_dashboard_edit_unsent(
    exc: Exception, url_path: str | None, action: str, reason: str
) -> NoReturn:
    """Raise for an edit that failed before anything was sent; a token rejected
    on connect (the error itself or its ``__cause__``) is reported as that auth
    error instead of under the code ``reason`` maps to. That includes a token
    rejected on this call's handshake; a probe failure cached by an
    earlier call arrives without a cause and keeps ``reason``'s code."""
    auth = exc if isinstance(exc, HomeAssistantAuthError) else exc.__cause__
    if isinstance(auth, HomeAssistantAuthError):
        exception_to_structured_error(
            auth,
            context={
                "action": action,
                "url_path": url_path,
                "reason": reason,
                "write_committed": False,
                "post_write_verified": False,
            },
        )
    raise_dashboard_edit_error(url_path, reason, str(exc), False, action)


def raise_dashboard_edit_fetch_error(
    exc: ToolError, url_path: str, action: str
) -> NoReturn:
    """Only Core's explicit config_not_found means an absent dashboard/config."""
    reason = (
        "not_found"
        if tool_error_ha_code(exc) == CONFIG_NOT_FOUND_CODE
        else "load_failed"
    )
    raise_dashboard_edit_error(
        url_path, reason, extract_tool_error_message(exc), False, action
    )


def raise_known_dashboard_save_rejection(
    refusal: HomeAssistantCommandError, url_path: str, action: str
) -> None:
    """Translate definite Core rejections; leave all other save errors unchanged.

    Lovelace's WebSocket wrapper reports missing configs as config_not_found.
    LovelaceConfig.async_save rejects non-storage implementations (including
    YAML) with HomeAssistantError("Not supported"), encoded as code "error".
    Require both that code and exact message: recovery-mode failures differ.
    """
    code, message = refusal.code, str(refusal)
    if code in {"unauthorized", "invalid_format"}:
        raise_dashboard_edit_error(url_path, code, message, False, action)
    if code == CONFIG_NOT_FOUND_CODE:
        raise_dashboard_edit_error(url_path, "not_found", message, False, action)
    if code == "error" and dashboard_save_not_supported(message):
        raise_dashboard_edit_error(
            url_path,
            "unsupported_mode",
            "Dashboard does not support storage-mode editing",
            False,
            action,
        )
    if code == "error" and dashboard_save_in_recovery_mode(message):
        # LovelaceStorage checks recovery mode before changing its live config.
        raise_dashboard_edit_error(url_path, "recovery_mode", message, False, action)


def raise_unverified_replacement(url_path: str, exc: ToolError) -> NoReturn:
    """Refuse a replacement whose current config cannot be read."""
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            "Cannot verify the current dashboard config before full replacement",
            details=extract_tool_error_message(exc),
            suggestions=["Retry; details names why the read failed"],
            context={
                "action": "set",
                "url_path": url_path,
                "reason": "load_failed",
                "write_committed": False,
                "post_write_verified": False,
            },
        )
    )
