"""Restores that drive a Core flow, which can apply a snapshot partly.

A flow helper, a config subentry and an integration's options are written back
through a flow, then read back: the readback, not the flow's own answer, says
whether the snapshot is in place.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from .backup_diff import json_equal
from .backup_manager import (
    _CAPTURE_TRANSIENT_ERRORS,
    BackupReadError,
    BackupRestoreError,
    InvalidBackupSnapshotError,
    MandatoryBackupError,
    safe_failure_detail,
)
from .tools.config_entry_flow import OptionsFlowError

logger = logging.getLogger(__name__)


def flow_failure_reason(error: BaseException) -> str:
    if isinstance(error, BackupReadError):
        return error.reason
    if isinstance(error, BackupRestoreError):
        return str(error.outcome.get("reason") or "restore_refused")
    if isinstance(error, InvalidBackupSnapshotError):
        return "invalid_snapshot"
    if isinstance(error, MandatoryBackupError):
        return "backup_capture_failed"
    return "upstream_error"


def log_flow_failure(step: str, error: BaseException) -> None:
    # Remote exceptions can contain submitted options or credentials. Preserve
    # only local storage diagnostics and explicitly safe capture details.
    detail = safe_failure_detail(error)
    logger.warning(
        "Flow helper restore step=%s failed: %s reason=%s%s",
        step,
        type(error).__name__,
        flow_failure_reason(error),
        f" detail={detail}" if detail else "",
    )


def _values(config: Any) -> list[str]:
    """Every value in ``config``, whatever keys and mappings hold it."""
    if not isinstance(config, dict):
        return [json.dumps(config, sort_keys=True)]
    return sorted(value for item in config.values() for value in _values(item))


async def verify_readback(
    read: Callable[[], Awaitable[Any]],
    expected: Any,
    keys: tuple[str, ...],
    *,
    implied: dict[str, Any] | None = None,
) -> Literal["matched", "mismatched", "unavailable"]:
    """Bound readback after a dispatched apply, including uncertain replies.

    ``implied`` is given for a snapshot that does not say which layout it is in.
    Core stores a form's answers in the current one (2027.1 moved those of
    template and time-of-day helpers), so the same values under other keys match
    too, with or without the answers the replay added (``implied``).
    """
    try:
        async with asyncio.timeout(5):
            restored = await read()
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("readback", err)
        return "unavailable"
    actual = {key: restored[key] for key in keys} if restored is not None else None
    if json_equal(expected, actual) or (
        implied is not None
        and _values(actual)
        in (_values(expected), sorted(_values(expected) + _values(implied)))
    ):
        return "matched"
    logger.warning("Flow helper restore step=readback reason=mismatch")
    return "mismatched"


async def apply_and_verify(
    label: str,
    apply: Callable[[], Awaitable[Any]],
    verify: Callable[[], Awaitable[Literal["matched", "mismatched", "unavailable"]]],
) -> Any:
    """Run a flow-driven restore, then confirm it by reading the result back."""
    try:
        result = await apply()
    except OptionsFlowError as err:
        logger.warning(
            "Flow helper restore step=flow failed: %s apply_status=%s reason=%s "
            "fields=%s cause=%s",
            type(err).__name__,
            err.apply_status,
            err.reason,
            list(err.fields),
            type(err.__cause__).__name__ if err.__cause__ else None,
        )
        if err.apply_status == "not_applied":
            raise BackupRestoreError(
                str(err)
                if err.reason
                else f"{label} flow refused the restore; nothing was applied",
                reason=err.reason,
                fields=list(err.fields),
            ) from err
        raise BackupRestoreError(
            f"{label} restore did not complete normally; inspect it before retrying",
            apply_status=err.apply_status,
            verification_status=await verify(),
            reason=err.reason,
            fields=list(err.fields),
        ) from err
    verification = await verify()
    if verification != "matched":
        outcome = "is unavailable" if verification == "unavailable" else "did not match"
        ran = result if isinstance(result, dict) else {}
        applied = ran.get("apply_status", "applied")
        said = "was applied" if applied == "applied" else "may not have been applied"
        raise BackupRestoreError(
            f"{label} restore {said}: verification {outcome}; inspect it first",
            apply_status=applied,
            verification_status=verification,
            **({"flow_end": ran["flow_end"]} if ran.get("flow_end") else {}),
        )
    return result
