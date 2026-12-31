"""The stored snapshots: listing, reading, identity, rotation, pins and deletion."""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict

import yaml  # type: ignore[import-untyped]

from ..backup_snapshot_identity import (
    listing_aliases,
    matches_listing_identity,
    might_name_multiple_stems,
)
from ..client.rest_client import HomeAssistantError
from .base import BackupManagerBase
from .errors import SnapshotInUseError
from .handlers import DomainHandler
from .storage import (
    _FILENAME_RE,
    PREVIOUS_PREFIX,
    SCHEMA_VERSION,
    _snapshot_order,
    previous_default_dir,
)

logger = logging.getLogger(__name__)


class BulkDeleteResult(TypedDict):
    """Keep filename lists stable while explaining safe, actionable refusals."""

    deleted: list[str]
    failed: list[str]
    failure_reasons: NotRequired[dict[str, Literal["snapshot_in_use"]]]


class SnapshotStoreMixin(BackupManagerBase):
    """Reads and removes snapshot files."""

    def _payload_entity_id(self, path: Path) -> str | None:
        """The id the snapshot at ``path`` was taken for, from its payload.

        Filename stems are ambiguous in both directions: the legacy stem for
        ``user/motion.yaml`` is ``user_motion.yaml``, which is also the
        CURRENT stem of a differently-named blueprint. The payload keeps the
        original id, so rotation and the entity filter behind ``list_snapshots``
        / ``delete_bulk`` ask it rather than trusting the name. A file that
        cannot be read answers ``None`` and is treated as not ours: skipping it
        wastes a rotation slot or hides it from one entity's listing, deleting
        it could destroy another entity's only restore point.

        Only the header is read. ``_write_snapshot`` emits ``entity_id`` before
        ``config`` (which can be a whole file), so the
        read stops at the ``config:`` line and never parses the body: every
        listing row opens its file, and an unfiltered listing of hundreds of
        whole-file snapshots has to stay a header read per row. The
        exception is a domain whose header can hold an alias
        (``snapshot_identity``): its payload is read whole.
        """
        handler = self.handler_for(path.name.split(".", 1)[0])
        if handler is not None and handler.snapshot_identity is not None:
            return self._snapshot_identity(path, handler.snapshot_identity)
        try:
            with path.open(encoding="utf-8") as handle:
                header: list[str] = []
                for line in handle:
                    if line.startswith("config:"):
                        break
                    header.append(line)
                loaded = yaml.safe_load("".join(header))
        except (OSError, yaml.YAMLError) as err:
            logger.warning(
                "Auto-backup: cannot identify %s, leaving it in place: %s",
                path.name,
                err,
            )
            return None
        if not isinstance(loaded, dict):
            return None
        found = loaded.get("entity_id")
        return found if isinstance(found, str) else None

    def _snapshot_identity(
        self, path: Path, identify: Callable[[str, Any], str]
    ) -> str | None:
        """Validate new/changed YAML once, including legacy alias headers.

        Rotation still enumerates and stats the history to discover imported or
        changed files, but it does not repeatedly parse unrelated YAML bodies.
        The cache is shared with listing/deletion and guarded across IO threads.
        """
        try:
            before = path.stat()
            signature = (
                before.st_dev,
                before.st_ino,
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            )
            # The cache holds the current folder's files, keyed by name.
            cacheable = path.parent == self._dir
            with self._entry_identity_lock:
                cached = self._entry_identity_cache.get(path.name)
                if cacheable and cached is not None and cached[0] == signature:
                    return cached[1]
            identity = None
            try:
                data = (
                    self.read_snapshot(path.name)
                    if cacheable
                    else self._load_snapshot(path, path.name)
                )
                entity_id = data.get("entity_id")
                if isinstance(entity_id, str):
                    identity = identify(entity_id, data.get("config"))
            except (ValueError, HomeAssistantError) as err:
                # A stable malformed file is cached as unowned, never deleted.
                # Parser messages may contain option values; retain only type.
                logger.warning(
                    "Auto-backup: cannot identify %s, leaving it in place: %s",
                    path.name,
                    type(err).__name__,
                )
            after = path.stat()
            if signature != (
                after.st_dev,
                after.st_ino,
                after.st_size,
                after.st_mtime_ns,
                after.st_ctime_ns,
            ):
                if cacheable:
                    self._forget_entry_identity(path.name)
                return None
        except OSError as err:
            logger.warning(
                "Auto-backup: cannot identify %s, leaving it in place: %s",
                path.name,
                type(err).__name__,
            )
            if path.parent == self._dir:
                self._forget_entry_identity(path.name)
            return None
        if cacheable:
            with self._entry_identity_lock:
                self._entry_identity_cache[path.name] = (signature, identity)
        return identity

    def _forget_entry_identity(self, name: str) -> None:
        with self._entry_identity_lock:
            self._entry_identity_cache.pop(name, None)

    def _rotate(
        self,
        handler: DomainHandler,
        entity_id: str,
        protected: frozenset[str] = frozenset(),
    ) -> None:
        domain = handler.domain
        ids = self._stored_ids(entity_id, domain)
        candidates: set[Path] = set()
        if handler.snapshot_identity is not None:
            # An older snapshot can carry an alias as its filename and header.
            candidates.update(self._dir.glob(f"{domain}.*.yaml"))
            names = {path.name for path in candidates}
            # Only this domain's history was listed; other domains keep theirs.
            with self._entry_identity_lock:
                for name in [
                    name
                    for name in self._entry_identity_cache
                    if name.startswith(f"{domain}.") and name not in names
                ]:
                    del self._entry_identity_cache[name]
        else:
            for safe in listing_aliases(ids):
                candidates.update(self._dir.glob(f"{domain}.{safe}.*.yaml"))
        files = sorted(
            (p for p in candidates if self._payload_entity_id(p) in ids),
            key=_snapshot_order,
        )
        excess = len(files) - self.retain_per_entity
        for old in files:
            if excess <= 0:
                break
            try:
                # A restore can pin a file after this rotation was dispatched.
                # Check and unlink atomically against those new pins as well as
                # the frozen pins retained after a cancelled caller unwinds.
                with self._snapshot_pin_lock:
                    if (
                        old.name in protected
                        or old.name in self._protected_snapshot_names
                    ):
                        continue
                    old.unlink()
                    self._forget_entry_identity(old.name)
                    excess -= 1
            except OSError as err:
                logger.warning("Auto-backup: failed to rotate %s: %s", old.name, err)

    # ----- list / read / delete ------------------------------------------

    def list_snapshots(
        self,
        *,
        domain: str | None = None,
        entity_id: str | None = None,
        limit: int | None = None,
        previous: bool = False,
    ) -> list[dict[str, Any]]:
        root = previous_default_dir() if previous else self._dir
        if not root.exists():
            return []
        # ``entity_id`` comparison: filenames hold the sanitized form (see
        # ``_safe_entity_id``: any char outside ``[A-Za-z0-9._-]`` becomes ``_``),
        # so composite IDs like ``area:foo`` would otherwise never match a filter
        # passed in original form; an id can stand for several stored ones
        # (``_stored_ids``). The stem only narrows the candidates: sanitising is
        # lossy in both directions (``user/motion.yaml``'s pre-digest stem IS
        # ``user_motion.yaml``'s current stem), so each stem match is confirmed
        # against the id the payload stores before it counts as this entity's.
        safe_filter = (
            set(listing_aliases(self._stored_ids(entity_id, domain)))
            if entity_id and not might_name_multiple_stems(entity_id)
            else None
        )
        out: list[dict[str, Any]] = []
        # Newest first by capture time — see ``_snapshot_order`` for why the
        # filename itself is not the key.
        for path in sorted(root.glob("*.yaml"), key=_snapshot_order, reverse=True):
            row = self._listing_row(
                path, domain=domain, safe_filter=safe_filter, entity_id=entity_id
            )
            if row is None:
                continue
            out.append(row)
            if limit and len(out) >= limit:
                break
        return out

    def _listing_row(
        self,
        path: Path,
        *,
        domain: str | None,
        safe_filter: set[str] | None,
        entity_id: str | None,
    ) -> dict[str, Any] | None:
        """One ``list_snapshots`` entry for ``path``, or ``None`` if filtered out."""
        meta = self._parse_filename(path.name)
        if meta is None:
            return None
        if domain and meta["domain"] != domain:
            return None
        handler = self.handler_for(meta["domain"])
        by_payload = handler is not None and handler.snapshot_identity is not None
        if safe_filter and not by_payload and meta["entity_id"] not in safe_filter:
            return None
        # Every row reports the id its payload names, not its stem: a filter
        # needs the stored id to settle the stem ambiguity anyway, and a stem
        # shown to the caller — digest or pre-digest — is a value the filter
        # would refuse or misroute, where the stored id is what the settings
        # UI and ha_manage_backup can send straight back and get that entity's
        # whole history. A file that cannot identify itself keeps its stem in an
        # unfiltered listing and is left out of a filtered one.
        payload_id = self._payload_entity_id(path)
        if entity_id and not matches_listing_identity(
            payload_id,
            self._stored_ids(entity_id, meta["domain"]),
            meta["entity_id"],
        ):
            return None
        if payload_id is not None:
            meta["entity_id"] = payload_id
        try:
            stat = path.stat()
        except OSError:
            return None
        meta["size"] = stat.st_size
        meta["mtime"] = stat.st_mtime
        return meta

    def _parse_filename(self, name: str) -> dict[str, Any] | None:
        m = _FILENAME_RE.match(name)
        if m is None:
            return None
        return {
            "name": name,
            "domain": m.group("domain"),
            "entity_id": m.group("entity_id"),
            "timestamp": m.group("ts"),
        }

    def read_snapshot(self, name: str) -> dict[str, Any]:
        return self._load_snapshot(self._resolve_snapshot_path(name), name)

    @staticmethod
    def _load_snapshot(path: Path, name: str) -> dict[str, Any]:
        text = path.read_text()
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as err:
            raise ValueError(f"Snapshot {name!r} is not valid YAML: {err}") from err
        if not isinstance(data, dict):
            raise ValueError(f"Snapshot {name!r} is not a YAML mapping")
        sv = data.get("schema_version")
        if sv != SCHEMA_VERSION:
            raise ValueError(
                f"Snapshot {name!r} has unsupported schema_version={sv!r} "
                f"(expected {SCHEMA_VERSION})"
            )
        return data

    def delete_snapshot(self, name: str) -> Path:
        if name.startswith(PREVIOUS_PREFIX):
            raise ValueError("Snapshots in the previous backup folder are read-only")
        path = self._resolve_snapshot_path(name)
        with self._snapshot_pin_lock:
            if name in self._protected_snapshot_names:
                raise SnapshotInUseError(
                    "Snapshot is in use by a capture or active restore; retry after it finishes"
                )
            path.unlink()
            self._forget_entry_identity(name)
        return path

    def delete_bulk(
        self,
        *,
        domain: str | None = None,
        entity_id: str | None = None,
        older_than_days: int | None = None,
    ) -> BulkDeleteResult:
        """Delete snapshots matching ``domain`` / original ``entity_id`` / age.

        Returns a dict ``{"deleted": [...], "failed": [...]}`` so callers
        can surface partial failures. ``failure_reasons`` optionally maps
        in-use filenames to a safe retryable code. Other exception details
        remain in the server WARNING log.
        """
        deleted: list[str] = []
        failed: list[str] = []
        failure_reasons: dict[str, Literal["snapshot_in_use"]] = {}
        cutoff: float | None = None
        if older_than_days is not None:
            if older_than_days < 0:
                raise ValueError("older_than_days must be >= 0")
            cutoff = time.time() - (older_than_days * 86400)
        for meta in self.list_snapshots(domain=domain, entity_id=entity_id):
            if entity_id and meta["entity_id"] not in self._stored_ids(
                entity_id, meta["domain"]
            ):
                continue
            if cutoff is not None and meta["mtime"] >= cutoff:
                continue
            try:
                self.delete_snapshot(meta["name"])
                deleted.append(meta["name"])
            except (OSError, ValueError) as err:
                failed.append(meta["name"])
                if isinstance(err, SnapshotInUseError):
                    failure_reasons[meta["name"]] = "snapshot_in_use"
                logger.warning(
                    "Auto-backup: bulk-delete failed for %s: %s", meta["name"], err
                )
        result: BulkDeleteResult = {"deleted": deleted, "failed": failed}
        if failure_reasons:
            result["failure_reasons"] = failure_reasons
        return result

    def _resolve_snapshot_path(self, name: str) -> Path:
        """Validate a snapshot name and return its absolute Path.

        Rejects any name that contains path separators or escapes the
        backup directory; a ``previous:`` name is looked up in the pre-#2372
        default folder.
        """
        root = self._dir
        if name.startswith(PREVIOUS_PREFIX):
            name, root = name[len(PREVIOUS_PREFIX) :], previous_default_dir()
        if not name or os.sep in name or "/" in name or ".." in name:
            raise ValueError(f"Invalid snapshot name: {name!r}")
        path = (root / name).resolve()
        # Defence-in-depth: post-resolve, verify still under its folder.
        try:
            path.relative_to(root.resolve())
        except ValueError as err:
            raise ValueError(f"Invalid snapshot name: {name!r}") from err
        if not path.is_file():
            raise FileNotFoundError(name)
        return path

    def _pin_name(self, name: str) -> str:
        """The name rotation sees: a ``previous:`` snapshot of the current
        folder (the backup directory set to the previous one) is its file."""
        bare = name.removeprefix(PREVIOUS_PREFIX)
        if bare != name and previous_default_dir().resolve() == self._dir.resolve():
            return bare
        return name

    def _protect_snapshot(self, name: str) -> None:
        name = self._pin_name(name)
        with self._snapshot_pin_lock:
            self._protected_snapshot_names[name] += 1

    def _unprotect_snapshot(self, name: str) -> None:
        name = self._pin_name(name)
        with self._snapshot_pin_lock:
            self._protected_snapshot_names[name] -= 1
            if not self._protected_snapshot_names[name]:
                del self._protected_snapshot_names[name]
