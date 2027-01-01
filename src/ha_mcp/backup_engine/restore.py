"""Restoring a snapshot, and comparing one with the live item."""

from __future__ import annotations

import asyncio
from contextlib import (
    nullcontext,
)
from pathlib import Path
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..backup_diff import (
    _TEXT_KIND,
    DiffResponse,
    DiffResponseText,
    _build_diff_response,
    _build_text_diff_response,
    _compute_json_patch,
    _summarize_patch_counts,
)
from ..backup_snapshot_identity import (
    safe_entity_id as _safe_entity_id,
)
from ..client.rest_client import HomeAssistantError
from .errors import (
    _RESTORE_ERRORS,
    ApplyStatus,
    BackupRestoreError,
    InvalidBackupSnapshotError,
    _raise_with_restore_outcome,
    _require_restore_safety,
    _snapshot_validation_message,
)
from .handlers import DomainHandler, Replacement, _no_safety_backup_warning
from .legacy import LegacyBackupMixin
from .storage import LEGACY_PREFIX, _await_backup_io, _validate_snapshot_envelope

# Output cap for diff_snapshot. Bounded payload keeps the tool response
# token-friendly even when the user diffs against a freshly-rewritten
# automation. Picked to comfortably cover typical edits (a handful of
# field changes) while still cutting off pathological cases like "I
# renamed every step of a 500-step script".
_MAX_PATCH_OPS = 200


class RestoreMixin(LegacyBackupMixin):
    """Writes a snapshot back, or diffs it."""

    # ----- restore -------------------------------------------------------

    async def _read_restore_snapshot(self, name: str) -> dict[str, Any]:
        """Preserve no-write knowledge only while loading the restore input."""
        try:
            data = await asyncio.to_thread(self.read_snapshot, name)
            _validate_snapshot_envelope(data)
        except FileNotFoundError as err:
            raise BackupRestoreError(
                f"Backup {name!r} not found",
                reason="snapshot_not_found",
                restored_from=name,
                safety_backup=None,
            ) from err
        except ValueError as err:
            raise BackupRestoreError(
                _snapshot_validation_message(err),
                reason="invalid_snapshot",
                restored_from=name,
                safety_backup=None,
            ) from err
        return data

    async def restore_snapshot(
        self, name: str, *, take_safety_backup: bool = True
    ) -> dict[str, Any]:
        if name.startswith(LEGACY_PREFIX):
            return await self._restore_legacy(
                name[len(LEGACY_PREFIX) :], take_safety_backup=take_safety_backup
            )
        self._protect_snapshot(name)
        try:
            data = await self._read_restore_snapshot(name)
            handler = await self._restore_handler(name, data)
            guard = (
                handler.restore_guard(self, self._client, data)
                if handler.restore_guard is not None
                else nullcontext()
            )
            async with guard:
                return await self._restore_snapshot_data(
                    name, data, handler, take_safety_backup=take_safety_backup
                )
        finally:
            self._unprotect_snapshot(name)

    async def _snapshot_handler(self, domain: str) -> DomainHandler | None:
        handler = self.handler_for(domain)
        if handler is None or handler.for_snapshot is None:
            return handler
        return await handler.for_snapshot(handler, self._client)

    async def _restore_handler(self, name: str, data: dict[str, Any]) -> DomainHandler:
        """The handler that restores a snapshot, once it accepted the snapshot;
        ``data`` then names the item it restores to."""
        outcome: dict[str, Any] = {
            "restored_from": name,
            "domain": data["domain"],
            "entity_id": data["entity_id"],
            "safety_backup": None,
        }
        try:
            handler = await self._snapshot_handler(data["domain"])
        except (ToolError, HomeAssistantError) as err:  # nothing is sent yet
            _raise_with_restore_outcome(
                err,
                {
                    **outcome,
                    "apply_status": "not_applied",
                    "verification_status": "not_run",
                },
            )
        if handler is None:
            raise BackupRestoreError(
                f"No restore handler registered for domain {data['domain']!r}",
                reason="unsupported_domain",
                **outcome,
            )
        if handler.validate_snapshot is not None:
            try:
                data["entity_id"] = handler.validate_snapshot(data)
            except InvalidBackupSnapshotError as err:
                failure = (
                    handler.restore_failure("snapshot_validation", err, "not_applied")
                    if handler.restore_failure is not None
                    else None
                ) or BackupRestoreError(str(err), reason="invalid_snapshot")
                failure.outcome = {**outcome, **failure.outcome}
                raise failure from err
        return handler

    async def _restore_snapshot_data(
        self,
        name: str,
        data: dict[str, Any],
        handler: DomainHandler,
        *,
        take_safety_backup: bool,
    ) -> dict[str, Any]:
        entity_id = data["entity_id"]
        config = data["config"]
        if handler.stored_config is not None:
            config = handler.stored_config(data)
        safety_path: Path | None = None
        outcome: dict[str, Any] = {
            "restored_from": name,
            "domain": handler.domain,
            "entity_id": entity_id,
            "safety_backup": None,
        }
        apply_status: ApplyStatus = "not_applied"
        step = "safety_preflight"
        try:
            needs_safety = (
                not handler.probe_target
                or await handler.fetch(self._client, entity_id) is not None
            )
            if needs_safety and (handler.forces_safety_backup or take_safety_backup):
                step = "safety_backup"
                safety_path = await self._capture_restore_safety(
                    handler, entity_id, outcome, config
                )
                if safety_path is not None:
                    self._protect_snapshot(safety_path.name)
                    await _await_backup_io(_require_restore_safety, safety_path)
                    outcome["safety_backup"] = safety_path.name
            apply_status = "unknown"
            step = "apply"
            # Commit to the absent-target branch: if an entry reappeared since
            # preflight, recreation refuses instead of editing it without safety.
            if handler.recreate is not None and safety_path is None:
                result = await handler.recreate(
                    self._client,
                    entity_id,
                    config,
                    self._replacement(handler.domain, entity_id),
                )
            else:
                result = await handler.restore(self._client, entity_id, config)
        except _RESTORE_ERRORS as err:
            failure = (
                handler.restore_failure(step, err, apply_status)
                if handler.restore_failure is not None
                else None
            )
            if failure is not None:
                failure.outcome = {**outcome, **failure.outcome}
                raise failure from err
            if isinstance(err, BackupRestoreError):
                err.outcome = {**outcome, **err.outcome}
                raise
            # The error keeps its own type and code; the safety backup to revert
            # with and any warnings ride along for the caller.
            _raise_with_restore_outcome(err, {**outcome, "apply_status": apply_status})
        finally:
            if safety_path is not None:
                self._unprotect_snapshot(safety_path.name)
        if handler.restored_outcome is not None:
            outcome.update(handler.restored_outcome(result, entity_id))
        return {**outcome, "result": result}

    def _replacement(self, domain: str, entity_id: str) -> Replacement:
        name = f"{domain}.{_safe_entity_id(entity_id)}"
        return Replacement(self._dir / ".recreated" / name)

    async def _capture_restore_safety(
        self,
        handler: DomainHandler,
        entity_id: str,
        outcome: dict[str, Any],
        config: Any,
    ) -> Path | None:
        """Take a restore's recovery point; a failed capture raises and blocks it."""
        checked = not handler.forces_safety_backup
        if checked and not getattr(self._settings, "enable_auto_backup", False):
            return None  # auto-backup off: no safety backup is promised
        # The restore overwrites the current state, so the throttle that a
        # recent snapshot of an older state set does not apply.
        target: str | None = entity_id
        if handler.safety_target is not None:
            target = await handler.safety_target(self._client, entity_id, config)
        path = None
        if target is not None:  # None: the item the restore writes is gone
            path = await self.maybe_snapshot(
                handler.domain,
                target,
                tool_name="ha_manage_backup.restore.safety",
                force=True,
                mandatory=True,
                holds=config.get("id")
                if checked and isinstance(config, dict)
                else None,
            )
            if path is None and handler.safety_missing is not None:
                raise handler.safety_missing()
        if checked and path is None:
            outcome["warnings"] = [_no_safety_backup_warning(handler, target, config)]
        return path

    # ----- diff ----------------------------------------------------------

    async def snapshot_comparison(self, name: str) -> tuple[dict[str, Any], Any]:
        """Read a snapshot and the live config for its stable target identity.
        The envelope carries the comparison's ``warnings``, never the file's."""
        data = await asyncio.to_thread(self.read_snapshot, name)
        _validate_snapshot_envelope(data)
        data["warnings"] = []
        domain = data["domain"]
        handler = await self._snapshot_handler(domain)
        if handler is None:
            raise LookupError(f"No diff handler registered for domain {domain!r}")
        if handler.validate_snapshot is not None:
            data["entity_id"] = handler.validate_snapshot(data)
        target: str | None = data["entity_id"]
        if handler.live_target is not None:
            target = await handler.live_target(
                self._client, data["entity_id"], data["config"]
            )
        current = await handler.fetch(self._client, target) if target else None
        if handler.compare is not None:
            current = await handler.compare(self._client, data, current)
        return data, current

    async def diff_snapshot(self, name: str) -> DiffResponse | DiffResponseText:
        """Compare a stored snapshot against the live config of the same entity.

        For structured (``"dict"``) snapshots, returns an RFC 6902-shaped
        JSON-Patch — the ops a client would apply to ``current`` to recover
        ``stored``. For text snapshots (file/YAML, ``kind: "text"``) returns
        a unified text diff instead. ``entity_missing`` flags the case where
        the target is gone from HA, so the diff has no live target to compare
        against; ``truncated`` flags that the diff exceeded its bound and was
        cut short to keep the tool response token-friendly.

        ``unchanged`` means the live config matches the snapshot — it is
        ``True`` only when the target exists *and* the diff is empty.
        Under ``entity_missing=True`` it is ``False``: there is no live
        target to match, so "no action needed" would be wrong (the
        empty diff is an artefact of the missing target, not a match).
        """
        if name.startswith(LEGACY_PREFIX):
            return await self._diff_legacy(name[len(LEGACY_PREFIX) :])
        data, current = await self.snapshot_comparison(name)
        domain = data["domain"]
        entity_id = data["entity_id"]
        stored = data["config"]
        captured_at = data.get("captured")
        if data.get("kind") == _TEXT_KIND:
            return _build_text_diff_response(
                name, domain, entity_id, captured_at, str(stored), current
            )
        if current is None:
            return _build_diff_response(
                name,
                domain,
                entity_id,
                captured_at,
                entity_missing=True,
                patch=[],
                counts=_summarize_patch_counts([]),
                truncated=False,
            )
        patch: list[dict[str, Any]] = []
        truncated = _compute_json_patch(stored, current, _MAX_PATCH_OPS, patch)
        return _build_diff_response(
            name,
            domain,
            entity_id,
            captured_at,
            entity_missing=False,
            patch=patch,
            counts=_summarize_patch_counts(patch),
            truncated=truncated,
            warnings=data["warnings"],
        )
