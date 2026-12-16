"""Developer-tool access to backup configuration and its human-only controls."""

from typing import Any

from ..errors import ErrorCode, create_error_response
from .dev_settings_files import settings_page_answer
from .helpers import raise_tool_error

_HUMAN_BACKUP_CONTROLS = frozenset(
    {
        "enable_snapshot_actions",
        "backup_read_only",
        "enable_settings_transfer_actions",
        # Snapshot deletion is a person's opt-in, never the agent's.
        "enable_snapshot_delete",
        "snapshot_delete_min_age_days",
    }
)


def dev_backup_config_fields() -> list[dict[str, Any]]:
    """Expose live values while marking human-managed controls read-only."""
    from ..settings_ui._handlers_backups import backup_config_fields

    fields = backup_config_fields()
    for row in fields:
        if row["field"] in _HUMAN_BACKUP_CONTROLS:
            row["editable"] = False
            row["locked_reason"] = "human_only"
    return fields


async def apply_dev_backup_config(
    server: Any, backup: dict[str, Any]
) -> dict[str, Any]:
    """Validate and apply agent-editable backup settings as one atomic request."""
    from ..settings_ui._handlers_backups import (
        _validate_backup_payload,
        apply_backup_config,
    )

    human_controls = _HUMAN_BACKUP_CONTROLS.intersection(backup)
    if human_controls:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "These backup controls are human-only and cannot be changed "
                "through the developer tool: " + ", ".join(sorted(human_controls)),
                suggestions=[
                    (
                        "Ask the user to change the controls in the Backups tab, "
                        "app configuration, or environment variables."
                    )
                ],
            )
        )
    clean, err = _validate_backup_payload(backup)
    if err is not None:
        raise_tool_error(
            create_error_response(ErrorCode.VALIDATION_INVALID_PARAMETER, err)
        )
    return settings_page_answer(await apply_backup_config(server, clean))
