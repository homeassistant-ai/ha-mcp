"""Capturing an item's state before a write."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import tempfile
import time
from contextlib import (
    nullcontext,
    suppress,
)
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from ..backup_snapshot_identity import (
    safe_entity_id as _safe_entity_id,
)
from ..utils.config_write_lock import file_write_lock
from .errors import (
    _CAPTURE_TRANSIENT_ERRORS,
    BackupCaptureSkipped,
    MandatoryBackupError,
    _require_holds,
    _skipped,
    safe_failure_detail,
)
from .handlers import DomainHandler
from .storage import SCHEMA_VERSION, _await_backup_io, _now_iso, _now_ts
from .store import SnapshotStoreMixin

logger = logging.getLogger(__name__)


# Soft cap on per-entity throttle/lock tracker size. Auto-pruning kicks
# in once exceeded; protects long-running servers from unbounded growth
# while staying well above any realistic HA install (typical: dozens to
# hundreds of entities edited per session).
TRACKER_SOFT_CAP = 10_000
TRACKER_PRUNE_BATCH = 1_000

# Captures of one entity inside one second before the manager gives up on a
# free name. Two is the realistic case (a save then a delete of the same
# blueprint); the cap bounds the number of publication attempts.
_MAX_SAME_SECOND = 100

# Sentinel returned by ``BackupManager._fetch_config_for_snapshot`` when there
# is nothing to snapshot — a handled transient fetch failure (already logged),
# or a None config for an entity that did not exist. Distinct from any real
# config value so the caller can tell "skip" from a genuine payload.
_SNAPSHOT_SKIP: Any = object()


class CaptureMixin(SnapshotStoreMixin):
    """Fetches an item and writes its snapshot."""

    async def maybe_snapshot(
        self,
        domain: str,
        entity_id: str,
        *,
        tool_name: str | None = None,
        force: bool = False,
        mandatory: bool = False,
        skip_reasons: list[str] | None = None,
        holds: Any = None,
    ) -> Path | None:
        """Capture a snapshot for ``domain:entity_id`` if throttle elapsed.

        Returns the Path written or None if skipped. In the default
        (best-effort) mode it never raises — errors are logged at WARNING (INFO for
        a by-design skip) and swallowed so the wrapped write can proceed regardless.

        ``mandatory=True`` makes the snapshot a precondition (file/YAML writes,
        #1579): a *genuine* capture failure — an unusable backup dir, a failed
        fetch, or a failed snapshot write (e.g. disk-full) — raises
        ``MandatoryBackupError`` so the caller can fail the write closed instead
        of overwriting un-backed-up content. A *legitimate* skip still returns
        None and lets the write proceed: nothing to snapshot for a new file/key
        (``config is None``) or a no-id create call, and a throttle skip (a
        recent snapshot already covers this entity).

        ``force=True`` bypasses the ``enable_auto_backup`` toggle and the
        per-entity throttle window so the caller can drive an explicit
        on-demand capture (the ``(edits, create)`` action on
        ``ha_manage_backup``). It also retries storage after an earlier
        directory failure; a fresh write must succeed before capture succeeds.
        The ``handler is None`` and ``config is None`` skips still
        apply (force can't conjure a snapshot for an entity that
        doesn't exist or has no registered handler).

        ``skip_reasons`` (best-effort mode) collects why a capture that was
        due did not happen, so the caller can tell its own caller.

        ``holds`` is the id the captured item must have; another item raises
        ``BackupRestoreError`` before anything is written.
        """
        entity_id = self._normalized_id(domain, entity_id)
        if not force:
            await self.ensure_directory_ready()
        handler = self._resolve_snapshot_handler(
            domain, entity_id, force=force, mandatory=mandatory
        )
        if handler is None:
            if self._init_dir_error is not None and skip_reasons is not None:
                skip_reasons.append(
                    _skipped(f"{domain}:{entity_id}", "directory unusable")
                )
            return None
        resolved = await self._resolve_alias(
            handler, entity_id, mandatory=mandatory, skip_reasons=skip_reasons
        )
        if resolved is None:
            return None
        entity_id = resolved
        key = f"{domain}:{entity_id}"
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            now = time.monotonic()
            throttle = self.throttle_seconds
            # Skip throttle if no prior snapshot exists for this key.
            # Using ``get(key, 0.0)`` would falsely block the first capture
            # whenever ``monotonic()`` < throttle (typical on a fresh process
            # in CI), since 0.0 would be treated as "last snapshot at
            # monotonic time 0".
            if (
                not force
                and throttle
                and key in self._last_snapshot
                and (now - self._last_snapshot[key]) < throttle
            ):
                return None
            config = await self._fetch_config_for_snapshot(
                handler, entity_id, key, mandatory=mandatory, skip_reasons=skip_reasons
            )
            if config is _SNAPSHOT_SKIP:
                return None
            if holds is not None:
                _require_holds(config, holds, entity_id)
            path = await self._write_and_rotate(
                handler, entity_id, key, config, tool_name, now, mandatory=mandatory
            )
            if path is None and skip_reasons is not None:
                # A failed write, or a snapshot that vanished before capture completed.
                skip_reasons.append(_skipped(key, "snapshot not saved"))
            return path

    async def _resolve_alias(
        self,
        handler: DomainHandler,
        entity_id: str,
        *,
        mandatory: bool,
        skip_reasons: list[str] | None,
    ) -> str | None:
        """The id an alias stands for, None when its item cannot be captured."""
        if (
            handler.is_alias is None
            or handler.snapshot_identity is None
            or not await handler.is_alias(self._client, entity_id)
        ):
            return entity_id
        config = await self._fetch_config_for_snapshot(
            handler,
            entity_id,
            f"{handler.domain}:{entity_id}",
            mandatory=mandatory,
            skip_reasons=skip_reasons,
        )
        if config is _SNAPSHOT_SKIP:
            return None
        # Resolved before bookkeeping; the capture reads the item again under
        # the lock, since another write may complete while it waits.
        return handler.snapshot_identity(entity_id, config)

    def _resolve_snapshot_handler(
        self, domain: str, entity_id: str, *, force: bool, mandatory: bool
    ) -> DomainHandler | None:
        """Run the pre-capture guards; return the handler or None to skip.

        Raises ``MandatoryBackupError`` for the fail-closed cases (an unusable
        backup dir, an unregistered domain) under ``mandatory``. A None return
        is a skip (feature disabled, no entity id, no handler, or an unusable
        backup dir outside ``mandatory``, which ``maybe_snapshot`` reports) —
        the caller returns None and lets the wrapped write proceed.
        """
        if self._init_dir_error is not None and not force:
            if mandatory:
                message = (
                    f"the auto-backup directory is unusable: {self._init_dir_error}"
                )
                raise MandatoryBackupError(
                    message,
                    safe_detail=message,
                    suggestions=[
                        (
                            "Check the auto-backup directory's permissions and "
                            "free space, or set HAMCP_BACKUP_DIR to a writable "
                            "path"
                        ),
                    ],
                )
            return None
        if not force and not self.enabled:
            return None
        if not entity_id:
            # Create-mode call with no ID yet — nothing to back up.
            return None
        handler = self.handler_for(domain)
        if handler is None:
            if mandatory:
                message = f"no auto-backup handler is registered for domain {domain!r}"
                raise MandatoryBackupError(message, safe_detail=message)
            logger.warning(
                "Auto-backup: no handler registered for domain %r — skipping",
                domain,
            )
            return None
        return handler

    async def _fetch_config_for_snapshot(
        self,
        handler: DomainHandler,
        entity_id: str,
        key: str,
        *,
        mandatory: bool,
        skip_reasons: list[str] | None = None,
    ) -> Any:
        """Fetch the pre-write config; return ``_SNAPSHOT_SKIP`` to skip capture.

        A handled transient fetch failure logs a WARNING, a ``BackupCaptureSkipped``
        an INFO; both return the sentinel (or raise ``MandatoryBackupError`` under
        ``mandatory``). A fetch that returns None because the entity did not exist
        logs a DEBUG and returns the sentinel. Any other value is the config.
        """
        try:
            config = await handler.fetch(self._client, entity_id)
        except _CAPTURE_TRANSIENT_ERRORS as err:
            # Degraded fetches (a non-list WS envelope from an auth-scope change
            # or API drift) raise rather than return None.
            # Auto-backup skips the snapshot instead of crashing the pipeline;
            # in a diff/restore the error reaches the tool layer. WARNING marks
            # "fetch broke", INFO a by-design skip, DEBUG "entity didn't exist".
            if mandatory:
                raise MandatoryBackupError(
                    f"could not back up {key}: {type(err).__name__}: {err}",
                    safe_detail=safe_failure_detail(err),
                ) from err
            if isinstance(err, BackupCaptureSkipped):
                logger.info("Auto-backup: not backing up %s — %s", key, err)
            else:
                logger.warning(
                    "Auto-backup: fetch failed for %s — %s: %s",
                    key,
                    type(err).__name__,
                    err,
                )
            if skip_reasons is not None:
                # Only locally authored detail: a remote error may carry values.
                detail = safe_failure_detail(err)
                skip_reasons.append(_skipped(key, detail or type(err).__name__))
            return _SNAPSHOT_SKIP
        if config is None:
            # Entity didn't exist at fetch time (create operation, or
            # already-deleted at remove time before our pre-fetch).
            logger.debug(
                "Auto-backup: fetch returned None for %s — skipping snapshot",
                key,
            )
            return _SNAPSHOT_SKIP
        return config

    async def _write_and_rotate(
        self,
        handler: DomainHandler,
        entity_id: str,
        key: str,
        config: Any,
        tool_name: str | None,
        now: float,
        *,
        mandatory: bool,
    ) -> Path | None:
        """Write the snapshot then rotate old files; return the written Path.

        Returns None on a handled (non-mandatory) write failure. Raises
        ``MandatoryBackupError`` under ``mandatory`` when the write genuinely
        fails (e.g. disk-full).
        """
        try:
            path = await _await_backup_io(
                self._write_snapshot, handler, entity_id, config, tool_name
            )
        except (OSError, yaml.YAMLError) as err:
            if mandatory:
                message = (
                    f"could not write the pre-write snapshot for {key}: "
                    f"{type(err).__name__}: {err}"
                )
                raise MandatoryBackupError(
                    message,
                    safe_detail=message if isinstance(err, OSError) else None,
                    suggestions=[
                        (
                            "Free up disk space, or delete old snapshots via "
                            "ha_manage_backup(scope='edits', action='delete')"
                        ),
                    ],
                ) from err
            logger.warning(
                "Auto-backup: write failed for %s — %s: %s",
                key,
                type(err).__name__,
                err,
            )
            return None
        # Filename order can move backward when a same-second suffix gap is
        # reused or the wall clock changes. Keep this capture alive throughout
        # its own rotation, including against explicit concurrent deletion.
        self._protect_snapshot(path.name)
        try:
            try:
                # Freeze pins before dispatch: cancellation must not unprotect
                # files from a rotation already running in the executor.
                with self._snapshot_pin_lock:
                    protected = frozenset(self._protected_snapshot_names)
                await _await_backup_io(self._rotate, handler, entity_id, protected)
            except OSError as err:
                logger.warning(
                    "Auto-backup: rotation failed for %s — %s: %s",
                    key,
                    type(err).__name__,
                    err,
                )
            if not await _await_backup_io(path.is_file):
                message = (
                    f"The new snapshot for {key} disappeared before capture completed"
                )
                if mandatory:
                    raise MandatoryBackupError(message, safe_detail=message)
                logger.warning("Auto-backup: %s", message)
                return None
            self._last_snapshot[key] = now
            self._maybe_prune_trackers()
            return path
        finally:
            self._unprotect_snapshot(path.name)

    def _maybe_prune_trackers(self) -> None:
        """Cap per-entity tracker growth.

        Once ``_last_snapshot`` exceeds ``TRACKER_SOFT_CAP``, drop the
        oldest ``TRACKER_PRUNE_BATCH`` entries. The lock map is left
        alone — removing a lock that another task is awaiting would race;
        each lock is small (~64 bytes) and HA installs never reach the
        cap in practice.
        """
        if len(self._last_snapshot) <= TRACKER_SOFT_CAP:
            return
        # Drop the oldest entries by monotonic timestamp.
        oldest = sorted(self._last_snapshot.items(), key=lambda kv: kv[1])[
            :TRACKER_PRUNE_BATCH
        ]
        for key, _ in oldest:
            self._last_snapshot.pop(key, None)
        logger.info(
            "Auto-backup: pruned %d oldest tracker entries (cap=%d, now=%d entries)",
            len(oldest),
            TRACKER_SOFT_CAP,
            len(self._last_snapshot),
        )

    def _write_snapshot(
        self,
        handler: DomainHandler,
        entity_id: str,
        config: Any,
        tool_name: str | None,
    ) -> Path:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            self._init_dir_error = f"{type(err).__name__}: {err}"
            self._directory_checked = True
            raise
        safe = _safe_entity_id(entity_id)
        ts = _now_ts()
        payload: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "domain": handler.domain,
            "entity_id": entity_id,
            "captured": _now_iso(),
            "tool": tool_name,
            "config": config,
        }
        if handler.kind is not None:
            payload["kind"] = handler.kind
        body = yaml.safe_dump(payload, default_flow_style=False, sort_keys=False)
        # mkstemp creates a unique 0600 inode before any configuration is written.
        fd, tmp_name = tempfile.mkstemp(
            prefix=".snapshot-", suffix=".tmp", dir=self._dir
        )
        try:
            try:
                stream = os.fdopen(fd, "w")
            except BaseException:
                os.close(fd)
                raise
            with stream:
                stream.write("# ha_mcp_backup\n" + body)
            target = self._publish_snapshot(tmp_name, handler.domain, safe, ts)
        finally:
            with suppress(OSError):
                Path(tmp_name).unlink()
        self._init_dir_error = None
        self._directory_checked = True
        logger.info("Auto-backup: snapshot written")
        return target

    def _publish_snapshot(self, source: str, domain: str, safe: str, ts: str) -> Path:
        stem = f"{domain}.{safe}.{ts}"
        windows = os.name == "nt"
        with (
            nullcontext()
            if windows
            else file_write_lock(
                self._dir / ".snapshot-publication.lock", required=True
            )
        ):
            for seq in range(_MAX_SAME_SECOND):
                suffix = f"_{seq:02d}" if seq else ""
                target = self._dir / f"{stem}{suffix}.yaml"
                try:
                    if windows:
                        os.rename(source, target)
                    else:
                        os.link(source, target)
                except FileExistsError:
                    continue
                except OSError as exc:
                    if windows or exc.errno not in {
                        errno.ENOSYS,
                        errno.EOPNOTSUPP,
                        errno.EPERM,
                        errno.EXDEV,
                    }:
                        raise
                    if os.path.lexists(target):
                        continue
                    os.replace(source, target)
                return target
        raise OSError(
            f"{_MAX_SAME_SECOND} snapshots of {domain}:{safe} inside one second"
        )
