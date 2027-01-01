"""Confirm a restore by reading it back.

A flow helper, a config subentry and an integration's options are put back as
Core stored them (``backup_stored_config``) or through a flow, which can apply a
snapshot partly: the readback, not the answer, says whether it is in place.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from .backup_diff import json_equal
from .backup_engine.errors import (
    _CAPTURE_TRANSIENT_ERRORS,
    BackupReadError,
    BackupRestoreError,
    InvalidBackupSnapshotError,
    MandatoryBackupError,
    safe_failure_detail,
)
from .tools.config_entry_flow import ImpliedAnswers, OptionsFlowError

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


def _leaves(config: Any, path: tuple[Any, ...] = ()) -> dict[tuple[Any, ...], Any]:
    """Every value in ``config`` by the keys that lead to it."""
    if not isinstance(config, dict):
        return {path: config}
    return {
        place: value
        for key, item in config.items()
        for place, value in _leaves(item, (*path, key)).items()
    }


def _same_but_for_sections(path: tuple[Any, ...], place: tuple[Any, ...]) -> bool:
    shorter, longer = sorted((path, place), key=len)
    keys = iter(longer)
    return path[-1] == place[-1] and all(key in keys for key in shorter)


def _moved(expected: Any, actual: Any, implied: ImpliedAnswers) -> bool:
    """Whether ``actual`` is ``expected`` in another layout: a section more or
    less around an option, or the option under the choice that shows it (a
    time-of-day helper's ``after_time`` is stored as ``after: {time: ...}``)."""
    wanted, left = _leaves(expected), _leaves(actual)
    for path, value in wanted.items():
        chosen = tuple(part for key in path for part in implied.get(key, (key,)))
        places = [path] if path in left else [p for p in left if p not in wanted]
        place = next(
            (
                p
                for p in places
                if _same_but_for_sections(path, p) or _same_but_for_sections(chosen, p)
            ),
            None,
        )
        if place is None or not json_equal(left.pop(place), value):
            return False
    added = dict(implied.values())
    return all(
        path[-1] in added and json_equal(added[path[-1]], value)
        for path, value in left.items()
    )


async def verify_readback(
    read: Callable[[], Awaitable[Any]],
    expected: Any,
    keys: tuple[str, ...],
    *,
    implied: ImpliedAnswers | None = None,
) -> Literal["matched", "mismatched", "unavailable"]:
    """Bound readback after a dispatched apply, including uncertain replies.

    ``implied`` is given for a snapshot that went through a form. Core stores a
    form's answers in the current layout (2027.1 moved those of
    template and time-of-day helpers), so an option that moved matches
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
        implied is not None and actual is not None and _moved(expected, actual, implied)
    ):
        return "matched"
    logger.warning("Flow helper restore step=readback reason=mismatch")
    return "mismatched"


async def apply_and_verify(
    label: str,
    apply: Callable[[], Awaitable[Any]],
    verify: Callable[[], Awaitable[Literal["matched", "mismatched", "unavailable"]]],
) -> Any:
    """Run a restore, then confirm it by reading the result back."""
    try:
        result = await apply()
    except OptionsFlowError as err:
        logger.warning(
            "Flow helper restore step=apply failed: %s apply_status=%s reason=%s "
            "fields=%s cause=%s",
            type(err).__name__,
            err.apply_status,
            err.reason,
            list(err.fields),
            type(err.__cause__).__name__ if err.__cause__ else None,
        )
        if err.apply_status == "not_applied":
            why: dict[str, Any] = {"flow_end": err.flow_end} if err.flow_end else {}
            raise BackupRestoreError(
                str(err)
                if err.reason
                else f"{label} restore was refused; nothing was applied",
                reason=err.reason,
                fields=list(err.fields),
                **why,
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
