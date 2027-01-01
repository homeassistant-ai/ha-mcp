"""What a capture or a restore can fail with, and how a failure is reported."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Literal, NoReturn

import yaml  # type: ignore[import-untyped]

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.websockets.exceptions import ConnectionClosed

from ..client.rest_client import HomeAssistantCommandError, HomeAssistantError
from ..errors import ErrorCode

# The names other modules import from here, except ``ApplyStatus``: CodeQL does
# not read a ``type`` statement as a definition and reports the export as undefined.
__all__ = [
    "BackupCaptureSkipped",
    "BackupReadError",
    "BackupRestoreError",
    "InvalidBackupSnapshotError",
    "MandatoryBackupError",
    "SnapshotInUseError",
    "_CAPTURE_TRANSIENT_ERRORS",
    "_RESTORE_ERRORS",
    "_raise_with_restore_outcome",
    "_require_holds",
    "_require_restore_safety",
    "_skipped",
    "_snapshot_validation_message",
    "restore_error_code",
    "safe_failure_detail",
]


# Expected failure modes for the capture pipeline. Anything outside this
# tuple is a bug (TypeError, AttributeError, KeyError, etc.) and should
# propagate to the wrapped tool's caller, not be silently swallowed.
# ``ToolError`` is included because the fetch path now delegates to the
# tool-layer ``_get_<entity>_config_internal`` helpers, which raise
# ``ToolError`` for HA-side fetch failures.
_CAPTURE_TRANSIENT_ERRORS: tuple[type[BaseException], ...] = (
    HomeAssistantError,
    OSError,
    TimeoutError,
    asyncio.TimeoutError,
    ConnectionError,
    ConnectionClosed,
    yaml.YAMLError,
    ToolError,
)

type ApplyStatus = Literal["not_applied", "unknown", "applied"]


class BackupReadError(HomeAssistantError):
    """A domain could not read a usable snapshot. The message is locally
    authored and names no stored value, so it is safe to show; ``reason`` is
    its diagnostic code."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class BackupCaptureSkipped(BackupReadError):
    """The item exists and has nothing to back up, by design. Best-effort
    capture logs it at INFO."""


class MandatoryBackupError(Exception):
    """A required pre-write snapshot could not be captured.

    Raised by ``maybe_snapshot(..., mandatory=True)`` when capture genuinely
    fails (fetch error, snapshot-write failure such as disk-full, or an
    unusable backup directory) — as opposed to a legitimate skip (nothing to
    snapshot for a new file/key). Deliberately a plain ``Exception`` and NOT a
    member of ``_CAPTURE_TRANSIENT_ERRORS`` so the ``@with_auto_backup``
    decorator's best-effort handler can't swallow it; the decorator maps it to
    a structured ``BACKUP_CAPTURE_FAILED`` error that fails the write closed.

    ``suggestions`` carries remediation surfaced in that structured error.
    """

    def __init__(
        self,
        message: str,
        *,
        suggestions: list[str] | None = None,
        safe_detail: str | None = None,
    ) -> None:
        super().__init__(message)
        self.suggestions = suggestions or []
        # Only locally authored diagnostics may opt in. Fetch/YAML exceptions
        # can include configuration values even when wrapped by this class.
        self.safe_detail = safe_detail

    @property
    def safe_cause(self) -> str:
        """The safe detail, else only the failing exception's class name."""
        return self.safe_detail or type(self.__cause__ or self).__name__


class BackupRestoreError(HomeAssistantError):
    """A restore outcome whose apply knowledge must survive caller mapping."""

    def __init__(
        self,
        message: str,
        *,
        apply_status: ApplyStatus = "not_applied",
        verification_status: Literal[
            "not_run", "matched", "mismatched", "unavailable"
        ] = "not_run",
        **outcome: Any,
    ) -> None:
        super().__init__(message)
        self.outcome = {
            **outcome,
            "apply_status": apply_status,
            "verification_status": verification_status,
        }


def restore_error_code(err: BackupRestoreError) -> ErrorCode:
    """The error code a refused or failed restore is reported with."""
    return {
        "snapshot_not_found": ErrorCode.RESOURCE_NOT_FOUND,
        "invalid_snapshot": ErrorCode.VALIDATION_INVALID_PARAMETER,
        "unsupported_domain": ErrorCode.VALIDATION_INVALID_PARAMETER,
        "backup_capture_failed": ErrorCode.BACKUP_CAPTURE_FAILED,
        "entry_deleted": ErrorCode.RESOURCE_NOT_FOUND,
        "entity_unavailable": ErrorCode.ENTITY_UNAVAILABLE,
        "entity_not_found": ErrorCode.ENTITY_NOT_FOUND,
    }.get(err.outcome.get("reason") or "", ErrorCode.SERVICE_CALL_FAILED)


class InvalidBackupSnapshotError(ValueError):
    """Persisted snapshot data is invalid, independently of live HA access."""


def _snapshot_validation_message(error: ValueError) -> str:
    """Keep local field-only validation messages, never raw YAML parser text."""
    return (
        str(error)
        if isinstance(error, InvalidBackupSnapshotError)
        else "Snapshot is invalid; inspect its YAML and schema version"
    )


def _skipped(key: str, cause: str) -> str:
    return f"No pre-write backup of {key} was taken: {cause}"


def safe_failure_detail(error: BaseException) -> str | None:
    """What may be shown of a failure: never a remote message, which can carry
    configuration values."""
    if isinstance(error, MandatoryBackupError):
        return error.safe_detail
    if isinstance(error, BackupReadError):
        return str(error)
    if isinstance(error, HomeAssistantCommandError) and error.code:
        # HA's structured code, not its message: unknown_command is the
        # ha_mcp_tools component being absent.
        return f"{type(error).__name__} ({error.code})"
    return None


class SnapshotInUseError(ValueError):
    """A snapshot is pinned by capture or restore and cannot be deleted yet."""


def _require_holds(config: Any, stored: Any, entity_id: str) -> None:
    """Block a restore whose safety backup would hold another item than the
    one it overwrites: an entity_id the registry cannot follow, renamed since
    the backup, can name another item."""
    held = config.get("id") if isinstance(config, dict) else None
    if held != stored:
        raise BackupRestoreError(
            f"Restore blocked: the safety backup would hold {held}, not {stored}, "
            f"which this restore overwrites: {entity_id} names another item since "
            "this backup. Nothing was changed.",
            reason="backup_capture_failed",
            suggestions=[
                f"Find the current entity_id of {stored} with ha_search",
                f"If {stored} has no entity, rename the entity that holds {entity_id}",
            ],
        )


def _raise_with_restore_outcome(
    err: BaseException, outcome: dict[str, Any]
) -> NoReturn:
    """Raise a failed restore write's error with the restore's outcome, so its
    caller still learns the safety backup to revert with.

    Every error keeps the outcome as ``restore_outcome`` for the Settings
    handler and is raised again as it is. A tool error reaches the MCP client
    as its JSON text alone, so it is raised as a copy with the outcome in that
    text as ``data``, chained to the original so logs keep where it failed.
    """
    err.restore_outcome = outcome  # type: ignore[attr-defined]
    original: BaseException = err
    if not isinstance(err, ToolError):
        raise original
    try:
        reply = json.loads(str(err))
    except ValueError:
        reply = None  # raised below, outside this handler, to keep its context
    if not isinstance(reply, dict):
        raise original
    data = reply.get("data")
    reply["data"] = {**data, **outcome} if isinstance(data, dict) else outcome
    carried = ToolError(
        json.dumps(reply, indent=2, default=str), log_level=err.log_level
    )
    carried.__dict__.update(err.__dict__)
    raise carried from err


_RESTORE_ERRORS: tuple[type[BaseException], ...] = (
    *_CAPTURE_TRANSIENT_ERRORS,
    MandatoryBackupError,
)


def _require_restore_safety(path: Path) -> None:
    """Check the recovery file after its restore pin closes the deletion race."""
    if not path.is_file():
        raise MandatoryBackupError(
            "The safety snapshot disappeared before restore; no changes were applied",
            safe_detail="safety snapshot disappeared",
        )
