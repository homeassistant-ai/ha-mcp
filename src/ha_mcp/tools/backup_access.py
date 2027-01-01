"""Argument validation and access checks for explicit backup tool actions."""

import json
import os
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..config import Settings, get_global_settings
from ..errors import ErrorCode, create_error_response
from .helpers import raise_tool_error
from .util_helpers import normalized_path, supervisor_path

_TRANSFER_FIELD = "enable_settings_transfer_actions"
_TRANSFER_ENV = "ENABLE_SETTINGS_TRANSFER_ACTIONS"

_VALID_COMBOS: set[tuple[str, str]] = {
    ("snapshot", "create"),
    ("snapshot", "list"),
    ("snapshot", "restore"),
    ("snapshot", "delete"),
    ("snapshot", "configure"),
    ("edits", "create"),
    ("edits", "list"),
    ("edits", "view"),
    ("edits", "diff"),
    ("edits", "restore"),
    ("edits", "delete"),
    ("settings", "export"),
    ("settings", "import"),
}


def gate_backup_combo(scope: str, action: str) -> None:
    """Reject unsupported scope/action pairs before dispatch."""
    if (scope, action) in _VALID_COMBOS:
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Invalid combination: scope={scope!r}, action={action!r}",
            context={"scope": scope, "action": action},
            suggestions=[
                "Valid combinations: "
                + ", ".join(sorted(f"({s},{a})" for s, a in _VALID_COMBOS)),
                "scope='snapshot' is for full HA tarball backups (heavy; a restore may restart HA)",
                "scope='edits' is for per-entity auto-backups produced by write tools (lightweight)",
                "scope='settings' exports or imports this server's settings file",
            ],
        )
    )


def require_backup_param(param_name: str, value: Any, scope: str, action: str) -> Any:
    """Validate a required parameter for the selected backup operation."""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"{param_name!r} is required for scope={scope!r}, action={action!r}",
                context={"scope": scope, "action": action, "missing_param": param_name},
            )
        )
    return value


def require_backup_access(settings: Settings, scope: str, action: str) -> None:
    """Gate explicit calls, including proxy dispatch, before any HA I/O.

    Automatic capture does not pass through this guard. The global/request
    read-only restriction takes precedence over the backup-specific controls.
    """
    from ..read_only import READ_ONLY_EXEMPT_TOOLS, require_write_access

    read_operation = (
        READ_ONLY_EXEMPT_TOOLS["ha_manage_backup"].blocked_write(
            {"scope": scope, "action": action}
        )
        is None
    )
    if not read_operation:
        require_write_access("ha_manage_backup")
    _enforce_backup_controls(settings, scope, action, read_operation)


def refuse_retention_change(settings: dict[str, Any]) -> None:
    """Refuse backup settings that say how many backups Home Assistant keeps,
    while snapshots may not be deleted: ``retention`` of the automatic backups,
    for all locations or for one, and the copies kept of an app's update backups.

    Home Assistant deletes the backups a lowered number no longer keeps, so
    ``enable_snapshot_delete`` decides on it as it does on a delete, whose age,
    newest and scheduled protections have no part in it."""
    agents = settings.get("agents")
    per_agent = agents.values() if isinstance(agents, dict) else ()
    carried = "add_on_backup_retain_copies" in settings or any(
        isinstance(part, dict) and "retention" in part
        for part in (settings, *per_agent)
    )
    if not carried or get_global_settings().enable_snapshot_delete:
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "Backup retention is not changed while 'Allow snapshot deletion' "
            "(enable_snapshot_delete) is off: Home Assistant deletes the backups "
            "a lower retention no longer keeps. A person turns it on in the "
            "Backups tab of the web settings UI, the app (add-on) configuration "
            "or the ENABLE_SNAPSHOT_DELETE environment variable; tools cannot.",
            suggestions=[
                (
                    "Leave retention and add_on_backup_retain_copies out to change "
                    "the other settings"
                )
            ],
        )
    )


def _settings_transfer_enabled(settings: Settings) -> bool:
    """The toggle's stored value, read on each call.

    The stdio sidecar's settings page writes the override file from another
    process, so this process's cached settings would miss a change; the app
    and environment variables keep their loaded value.
    """
    from .._version import is_running_in_addon
    from ..config_backup import (
        _coerce_backup_override_value,
        _read_backup_override_file,
    )

    if is_running_in_addon() or os.environ.get(_TRANSFER_ENV) is not None:
        return bool(settings.enable_settings_transfer_actions)
    raw = _read_backup_override_file().get(_TRANSFER_FIELD, False)
    ok, value = _coerce_backup_override_value(_TRANSFER_FIELD, bool, raw)
    return ok and value is True


def _enforce_backup_controls(
    settings: Settings, scope: str, action: str, read_operation: bool
) -> None:
    if scope == "snapshot" and not settings.enable_snapshot_actions:
        raise_tool_error(
            create_error_response(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "Full Home Assistant snapshot actions are disabled "
                "(enable_snapshot_actions=false), including listing. "
                "Per-edit backups remain available subject to backup_read_only.",
                context={
                    "scope": scope,
                    "action": action,
                    "enable_snapshot_actions": False,
                },
                suggestions=[
                    "Use scope='edits' to inspect per-edit backups.",
                    (
                        "A human can enable snapshot actions in the Backups tab, app "
                        "configuration, or ENABLE_SNAPSHOT_ACTIONS environment variable. "
                        "Developer tools cannot change this control."
                    ),
                ],
            )
        )
    if scope == "settings" and not _settings_transfer_enabled(settings):
        raise_tool_error(
            create_error_response(
                ErrorCode.CONFIG_VALIDATION_FAILED,
                "Settings export and import through ha_manage_backup are off "
                "(enable_settings_transfer_actions=false).",
                context={"scope": scope, "action": action},
                suggestions=[
                    (
                        "Ask the user to turn on 'Allow ha_manage_backup to export and "
                        "import settings' in the web settings UI's Backups tab, or set "
                        "ENABLE_SETTINGS_TRANSFER_ACTIONS=true. Tools cannot change it."
                    ),
                ],
            )
        )
    if settings.backup_read_only is True and not read_operation:
        raise_tool_error(
            create_error_response(
                ErrorCode.READ_ONLY_MODE,
                "Backup Read Only is enabled (backup_read_only=true). Explicit "
                "backup creation, restore, and deletion are blocked in the edits "
                "and snapshot scopes, as are a settings import and changing Home "
                "Assistant's backup settings. "
                "Automatic pre-edit capture still follows enable_auto_backup.",
                context={"scope": scope, "action": action, "backup_read_only": True},
                suggestions=[
                    (
                        "Use edits.list, edits.view, edits.diff, or snapshot.list "
                        "when snapshot actions are enabled."
                    ),
                    (
                        "A human can change Backup Read Only in the Backups tab, app "
                        "configuration, or BACKUP_READ_ONLY environment variable. "
                        "Developer tools cannot change this control."
                    ),
                ],
            )
        )


# Generic routes (ha_call_service and the Code Mode bridges) that perform the
# same operations as ha_manage_backup(scope="snapshot"), mapped to
# the equivalent action so the backup controls cannot be bypassed through them.
_SNAPSHOT_SERVICE_ACTIONS: dict[tuple[str, str], str] = {
    ("backup", "create"): "create",
    ("backup", "create_automatic"): "create",
    ("hassio", "backup_full"): "create",
    ("hassio", "backup_partial"): "create",
    ("hassio", "restore_full"): "restore",
    ("hassio", "restore_partial"): "restore",
}
_SNAPSHOT_WS_ACTIONS: dict[str, str] = {
    "backup/details": "list",
    "backup/info": "list",
    "backup/generate": "create",
    "backup/generate_with_automatic_settings": "create",
    "backup/restore": "restore",
    "backup/delete": "delete",
    "backup/config/update": "configure",
    "hassio/update/config/update": "configure",
}


def _supervisor_backup_action(endpoint: Any, method: Any) -> str | None:
    """Classify a request against Supervisor's ``/backups`` API, or one that
    changes its default backup location."""
    if not isinstance(endpoint, str):
        return None
    path = supervisor_path(endpoint)
    if path == "/mounts/options":
        return "configure"
    if path != "/backups" and not path.startswith("/backups/"):
        return None
    verb = str(method).strip().lower()
    if verb == "get":
        return "list"
    if verb == "delete":
        return "delete"
    return "restore" if "/restore" in path else "create"


def _service_action(domain: Any, service: Any) -> str | None:
    key = (str(domain or "").strip().lower(), str(service or "").strip().lower())
    return _SNAPSHOT_SERVICE_ACTIONS.get(key)


def _snapshot_route_action(
    domain: str | None,
    service: str | None,
    ws_command: str | None,
    ws_params: dict[str, Any] | None,
    rest_path: str | None,
) -> str | None:
    if rest_path is not None:
        parts = normalized_path(rest_path).split("/")
        if len(parts) == 4 and parts[1] == "services":
            return _service_action(parts[2], parts[3])
        if len(parts) > 2 and parts[1] == "hassio":
            return _supervisor_backup_action("/".join(parts[2:]), "post")
        return None
    if ws_command is None:
        return _service_action(domain, service)
    command = ws_command.strip().lower()
    params = ws_params or {}
    if command == "call_service":
        return _service_action(params.get("domain"), params.get("service"))
    if command == "supervisor/api":
        return _supervisor_backup_action(params.get("endpoint"), params.get("method"))
    return _SNAPSHOT_WS_ACTIONS.get(command)


def _require_snapshot_route_access(action: str | None) -> None:
    if action is None:
        return
    if action == "delete":
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Full Home Assistant snapshot deletion is only available through "
                "ha_manage_backup.",
                context={"scope": "snapshot", "action": action},
                suggestions=[
                    (
                        "Use ha_manage_backup(scope='snapshot', action='delete') so "
                        "enable_snapshot_delete and its protections apply."
                    )
                ],
            )
        )
    _enforce_backup_controls(
        get_global_settings(), "snapshot", action, action == "list"
    )


def guard_snapshot_route(
    *,
    domain: str | None = None,
    service: str | None = None,
    ws_command: str | None = None,
    ws_params: dict[str, Any] | None = None,
    rest_path: str | None = None,
) -> None:
    """Apply the snapshot backup controls to a generic service, WS or REST call.

    Deletion is always refused here: enable_snapshot_delete and the
    newest/scheduled/age protections only run inside ha_manage_backup. A change
    of how many backups are kept needs enable_snapshot_delete, as there.
    """
    _require_snapshot_route_access(
        _snapshot_route_action(domain, service, ws_command, ws_params, rest_path)
    )
    if _SNAPSHOT_WS_ACTIONS.get((ws_command or "").strip().lower()) == "configure":
        refuse_retention_change(ws_params or {})


_CORE_TOOL_COMMANDS = ("ha_mcp_tools/llm_tool_call", "ha_mcp_tools/core_tools")


def core_tool_limits() -> dict[str, list[str]]:
    """What the snapshot controls leave of the tools Core's backup integration
    gives assistants, as the keys the component's Core-tool commands take."""
    settings = get_global_settings()
    if not settings.enable_snapshot_actions:
        return {"no_tools_of": ["backup"], "read_only_tools_of": []}
    if settings.backup_read_only is True:
        return {"no_tools_of": [], "read_only_tools_of": ["backup"]}
    return {"no_tools_of": [], "read_only_tools_of": []}


def with_core_tool_limits(message: dict[str, Any]) -> dict[str, Any]:
    """A raw frame for one of the component's Core-tool commands with the
    limits the settings give, whatever limits the frame came with."""
    if message.get("type") in _CORE_TOOL_COMMANDS:
        return {**message, **core_tool_limits()}
    return message


def refuse_held_core_tool(reason: str) -> None:
    """Raise the snapshot controls' own refusal for a backup tool the component
    held back: every one with snapshot actions off, a writing one otherwise."""
    reads = reason == "integration"
    _enforce_backup_controls(
        get_global_settings(), "snapshot", "list" if reads else "create", reads
    )


def snapshot_route_refusal(
    *,
    ws_command: str | None = None,
    ws_params: dict[str, Any] | None = None,
    rest_path: str | None = None,
) -> str | None:
    """Return the snapshot-control refusal as text for the Code Mode bridges."""
    try:
        guard_snapshot_route(
            ws_command=ws_command, ws_params=ws_params, rest_path=rest_path
        )
    except ToolError as exc:
        error = json.loads(str(exc))["error"]
        suggestions = error.get("suggestions") or [error.get("suggestion", "")]
        return " ".join([error["message"], *suggestions]).strip()
    return None
