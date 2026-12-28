"""What the developer tool shares with the settings page: the handlers' answers
and the whole-file settings transfer."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, NoReturn

from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error

if TYPE_CHECKING:
    from starlette.responses import JSONResponse

    from ..server import HomeAssistantSmartMCPServer
    from ..settings_ui._handlers_transfer import ImportLimits, TransferFailed


def settings_page_answer(response: JSONResponse) -> dict[str, Any]:
    """The tool's result for a settings page handler's ``response``: its body,
    or the same error the page shows."""
    body = json.loads(bytes(response.body))
    if response.status_code >= 400:
        raise_tool_error(body)
    return {"success": True, "data": body}


async def export_settings_file(
    server: HomeAssistantSmartMCPServer | None,
) -> dict[str, Any]:
    """The settings page's export, without the HA entry's connection."""
    from ..settings_ui._handlers_transfer import TransferFailed, export_bundle

    try:
        return {"success": True, "settings_file": await export_bundle(server)}
    except TransferFailed as err:
        _raise_transfer_error(err)


async def import_settings_file(
    server: HomeAssistantSmartMCPServer | None, settings_file: dict[str, Any] | None
) -> dict[str, Any]:
    """Apply an export as the settings page's import does."""
    from ..settings_ui._handlers_transfer import TransferFailed, import_bundle
    from .tools_dev import _require_security_policy_access

    if settings_file is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Importing needs settings_file: an export's settings_file, or a "
                "file downloaded from a settings page.",
            )
        )
    try:
        return await import_bundle(server, settings_file, _agent_limits())
    except TransferFailed as err:
        if err.code == "access_required":
            _require_security_policy_access(_GUARDED_CHANGES)
        _raise_transfer_error(err)


_GUARDED_CHANGES = (
    "import tool security policies, entity visibility, File & YAML Tools "
    "permissions or the enable_tool_security_policies switch"
)
_SWITCH = "enable_tool_security_policies"


def _agent_limits() -> ImportLimits:
    """Hold an agent's import to the limits of the single-setting actions.

    The human-only settings keep this server's values, and changing what
    limits the agent needs dev_tools_security_policy_access. The import
    applies both against the settings it replaces, under its write lock.
    """
    from ..settings_ui._handlers_transfer import ImportLimits
    from .dev_backup import _HUMAN_BACKUP_CONTROLS
    from .tools_dev import _HUMAN_ONLY_SETTINGS, _security_policy_access_enabled

    def allow(old: dict[str, Any], new: dict[str, Any]) -> bool:
        changed = any(
            old.get(k) != new.get(k) for k in ("policy", "visibility", "permissions")
        )
        switch = (old.get("features") or {}).get(_SWITCH) != (
            new.get("features") or {}
        ).get(_SWITCH)
        return not (changed or switch) or _security_policy_access_enabled()

    return ImportLimits(
        keep={"features": _HUMAN_ONLY_SETTINGS, "backup": _HUMAN_BACKUP_CONTROLS},
        allow=allow,
    )


def _raise_transfer_error(err: TransferFailed) -> NoReturn:
    error_code = ErrorCode.CONFIG_INVALID
    suggestion = "Use a file exported by HA-MCP's settings page or export_settings"
    if err.code in {"rollback_incomplete", "restore_failed", "export_failed"}:
        error_code = ErrorCode.SERVICE_CALL_FAILED
        suggestion = "Check the Home Assistant / server log for the failing step"
    elif err.code == "too_large":
        suggestion = "The settings exceed the 4 MiB transfer limit"
    message = f"Settings transfer refused: {err.code}"
    if err.detail:
        message += f". {err.detail}"
    raise_tool_error(
        create_error_response(error_code, message, suggestions=[suggestion])
    )
