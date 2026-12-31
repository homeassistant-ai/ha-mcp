"""The seam between the engine and a backup domain: ``DomainHandler`` and its parts."""

from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Awaitable, Callable
from contextlib import (
    AbstractAsyncContextManager,
    suppress,
)
from dataclasses import KW_ONLY, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .errors import ApplyStatus, BackupRestoreError, MandatoryBackupError
from .storage import _await_backup_io

if TYPE_CHECKING:
    from .base import BackupManagerBase

logger = logging.getLogger(__name__)

# The names other modules import from here.
__all__ = [
    "DomainHandler",
    "HandlerFamily",
    "LegacyStore",
    "Replacement",
    "_no_safety_backup_warning",
]


def _no_safety_backup_warning(
    handler: DomainHandler, target: str | None, config: Any
) -> str:
    """Say why a restore goes ahead without a safety backup."""
    if target is None:  # safety_target: the item no longer exists
        held = config if isinstance(config, dict) else {}
        gone = (
            handler.gone_label(held)
            if handler.gone_label
            else f"{handler.domain} {held.get('id')}"
        )
    elif handler.stable_ids:
        gone = target
    else:
        return (
            f"No safety backup was taken: nothing was found under {target}. If it "
            "was renamed since this backup, the restore overwrites its current state "
            "without one."
        )
    return (
        f"No safety backup was taken: {gone} no longer exists, so this restore "
        "overwrites none of its state."
    )


# ----------------------------- handler protocol -----------------------------

FetchFn = Callable[[Any, str], Awaitable[Any]]
RestoreFn = Callable[[Any, str, Any], Awaitable[Any]]


class Replacement:
    """The id of the item a restore created for a deleted one.

    A created item can get a new id, so the deleted one stays absent; the record,
    kept beside the snapshots, is how a repeated restore finds it.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    async def read(self) -> str | None:
        """The recorded id, None when no restore recreated the item."""
        try:
            return await _await_backup_io(self._path.read_text, "utf-8")
        except FileNotFoundError:
            return None
        except OSError as err:
            raise BackupRestoreError(
                "The record of an earlier restore could not be read "
                f"({type(err).__name__}); nothing was changed",
                reason="replacement_unreadable",
            ) from err

    def _save(self, new_id: str) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(new_id)
            os.replace(tmp_name, self._path)
        finally:
            with suppress(OSError):
                Path(tmp_name).unlink()

    async def record(self, new_id: str) -> bool:
        """Whether the record was saved. The item exists either way, so a
        failure is the caller's to report, not the restore's to fail on."""
        try:
            await _await_backup_io(self._save, new_id)
        except OSError as err:
            logger.warning(
                "Auto-backup: could not record a recreated item: %s",
                type(err).__name__,
            )
            return False
        return True


RecreateFn = Callable[[Any, str, Any, Replacement], Awaitable[Any]]
type _Snapshot = dict[str, Any]


@dataclass(frozen=True)
class LegacyStore:
    """Whole-item backups from before the edits store (pre-#1579), which one
    domain can still list, read and restore."""

    # The entries and, when they could not be listed, why.
    entries: Callable[[Any], Awaitable[tuple[list[dict[str, Any]], str | None]]]
    # One entry; raises FileNotFoundError or ValueError.
    read: Callable[[Any, str], Awaitable[dict[str, Any]]]
    # The live item an entry is compared with.
    fetch_live: FetchFn


@dataclass(frozen=True)
class DomainHandler:
    """What one backup domain does, and the rules in which it differs.

    ``domain`` is the backup-domain key: exactly what the decorator passes as
    ``domain=`` and what gets baked into snapshot filenames. ``fetch`` reads the
    item's pre-write state, None when it does not exist; ``restore`` writes a
    snapshot's config back. Every other field is optional, and a domain sets
    only the ones it needs: left out, the engine's default applies.
    """

    domain: str
    fetch: FetchFn
    restore: RestoreFn
    _: KW_ONLY

    # --- naming: which item an id means
    # The id a snapshot is filed under, for the one the caller gave.
    normalize_id: Callable[[str], str] | None = None
    # Every stored id that counts as this one, the one a snapshot is filed under
    # included: in a filtered listing, a bulk delete and rotation.
    stored_ids: Callable[[str], tuple[str, ...]] | None = None
    # Whether this id is only an alias; ``snapshot_identity`` of the fetched
    # config, which this field needs, is then the id to file the snapshot under.
    is_alias: Callable[[Any, str], Awaitable[bool]] | None = None
    # The item a snapshot (its entity_id and config) belongs to, when its
    # header and file name cannot be trusted to say. Raises ValueError or
    # HomeAssistantError when it cannot tell.
    snapshot_identity: Callable[[str, Any], str] | None = None

    # --- capture
    # The ``kind`` marker of the domain's snapshots; ``"text"`` ones are diffed
    # as text.
    kind: str | None = None
    # Held around a tool's write and the capture before it.
    write_guard: (
        Callable[[BackupManagerBase, Any, str], AbstractAsyncContextManager[Any]] | None
    ) = None

    # --- reading a snapshot back
    # This handler with the rules of a stored snapshot, when those depend on what
    # Home Assistant offers now.
    for_snapshot: Callable[[DomainHandler, Any], Awaitable[DomainHandler]] | None = None
    # Refuse a corrupt snapshot (InvalidBackupSnapshotError) before its item is
    # read or anything is changed; returns the id it restores to.
    validate_snapshot: Callable[[_Snapshot], str] | None = None
    # The config ``restore`` takes, for a snapshot in an older format.
    stored_config: Callable[[_Snapshot], Any] | None = None

    # --- restore
    # Held from before the safety backup until the restore is done.
    restore_guard: (
        Callable[[BackupManagerBase, Any, _Snapshot], AbstractAsyncContextManager[Any]]
        | None
    ) = None
    # The id the safety backup is taken under; None when the item is gone.
    safety_target: Callable[[Any, str, Any], Awaitable[str | None]] | None = None
    # The restore can apply partly, so its safety backup is taken whatever the
    # settings say, and what it finds is not compared with the snapshot's id.
    forces_safety_backup: bool = False
    # Read the target before the safety backup; an absent one needs none.
    probe_target: bool = False
    # The error for a target found and then missing from its safety backup.
    safety_missing: Callable[[], MandatoryBackupError] | None = None
    # Creates the item again; used instead of ``restore`` when no safety backup
    # was taken, which means the item is absent only with
    # ``forces_safety_backup``. Must refuse to edit one that is back.
    recreate: RecreateFn | None = None
    # The error to report for a failed step (``snapshot_validation``,
    # ``safety_preflight``, ``safety_backup`` or ``apply``), None for the
    # engine's own.
    restore_failure: (
        Callable[[str, BaseException, ApplyStatus], BackupRestoreError | None] | None
    ) = None
    # What a finished restore reports beside its result.
    restored_outcome: Callable[[Any, str], dict[str, Any]] | None = None
    # How the warning for a missing safety backup names an item that is gone.
    gone_label: Callable[[dict[str, Any]], str] | None = None
    # A rename never changes an item's id, so a missing one means it was deleted.
    stable_ids: bool = False

    # --- diff
    # The id the snapshot's item has now.
    live_target: Callable[[Any, str, Any], Awaitable[str | None]] | None = None
    # The live config as the diff compares it, given what ``fetch`` found (None
    # for a missing item). May trim the snapshot's config and set its
    # ``warnings``.
    compare: Callable[[Any, _Snapshot, Any], Awaitable[Any]] | None = None

    # --- the store from before #1579; one registered domain at most has it
    legacy: LegacyStore | None = None

    def __post_init__(self) -> None:
        if self.recreate is not None and not self.forces_safety_backup:
            raise ValueError("recreate needs forces_safety_backup")
        if self.is_alias is not None and self.snapshot_identity is None:
            raise ValueError("is_alias needs snapshot_identity")


@dataclass(frozen=True)
class HandlerFamily:
    """Domains named by a pattern, whose handlers are built on lookup."""

    # The handler for a name of this pattern, None for any other. A handler is
    # never registered, so a mistyped name stays out of ``supported_domains``,
    # and ``stored_ids`` and ``legacy`` have no effect on it.
    handler: Callable[[str], DomainHandler | None]
    # What ``supported_domains`` lists among the registered domains.
    domains: Callable[[Any], Awaitable[list[str]]]
    # The pattern listed after them all, for names ``domains`` cannot list.
    placeholder: str | None = None
