"""Whole-item backups from before the edits store (pre-#1579)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from ..backup_diff import (
    DiffResponseText,
    _build_text_diff_response,
)
from .capture import CaptureMixin
from .handlers import DomainHandler, LegacyStore
from .storage import LEGACY_PREFIX


class LegacyBackupMixin(CaptureMixin):
    """Lists, reads, compares and restores ``legacy:`` entries."""

    # ----- legacy store (pre-#1579 .ha_mcp_tools_backups/) ---------------

    def _legacy(self) -> tuple[DomainHandler, LegacyStore] | None:
        """The domain that reads the legacy store, and the store."""
        return next(
            ((h, h.legacy) for h in self._handlers.values() if h.legacy is not None),
            None,
        )

    def _require_legacy(self) -> tuple[DomainHandler, LegacyStore]:
        found = self._legacy()
        if found is None:
            raise LookupError("No handler registered for the legacy backups")
        return found

    async def list_legacy(self) -> tuple[list[dict[str, Any]], str | None]:
        """List the pre-#1579 ``.bak`` backups.

        Each entry is normalized to a synthetic ``name`` (``legacy:<file>``)
        plus ``source="legacy"`` and the decode hints (``file_path`` /
        ``path_ambiguous``) so the caller can route view/diff/restore and warn
        on un-restorable (ambiguous) names. Returns ``(entries,
        unavailable_reason)``: entries is ``[]`` when the component is
        outdated, unconfigured, or absent — ``list`` still works — and the reason
        (when set) lets the caller flag the omission.
        """
        if (found := self._legacy()) is None:
            return [], None
        handler, store = found
        backups, unavailable_reason = await store.entries(self._client)
        out: list[dict[str, Any]] = []
        for b in backups:
            filename = b.get("filename")
            if not isinstance(filename, str):
                continue
            out.append(
                {
                    "name": f"{LEGACY_PREFIX}{filename}",
                    "domain": handler.domain,
                    "entity_id": b.get("file_path"),
                    "timestamp": b.get("timestamp"),
                    "size": b.get("size"),
                    "source": "legacy",
                    "path_ambiguous": b.get("path_ambiguous", True),
                }
            )
        return out, unavailable_reason

    async def read_legacy(self, filename: str) -> dict[str, Any]:
        """Read one legacy ``.bak`` (raw content + decode hints), with the errors
        the edits-store read raises: ``FileNotFoundError`` for a missing backup,
        ``ValueError`` for any other failure.
        """
        _handler, store = self._require_legacy()
        return await store.read(self._client, filename)

    async def list_edits_and_legacy(
        self,
        *,
        domain: str | None = None,
        entity_id: str | None = None,
        limit: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[str]]:
        """Edits-store snapshots plus pre-#1579 legacy ``.bak`` entries (#1579).

        ``list_snapshots`` is sync (dir glob, run off-thread); the legacy store
        is an async component service call — so the merge lives here, off the
        sync path, keeping the tool layer source-agnostic. Legacy is merged
        only on a list unfiltered or filtered by the domain that reads it: its
        decoded ``entity_id`` is a best-effort path, not the sanitized form the
        entity filter matches on.

        Legacy entries get reserved room within ``limit`` so a full edits store
        (>= ``limit`` snapshots) can't truncate the few historical legacy
        entries out of the listing — surfacing them is the whole point.

        Returns ``(entries, warnings)``: when the legacy sub-fetch was
        suppressed (tools entry not set up / component outdated), ``warnings``
        says so, so the tool response doesn't read as a clean, complete list
        with the ``.bak`` history silently missing (#1996).
        """
        await self.ensure_directory_ready()
        found = self._legacy()
        want_legacy = (
            found is not None
            and domain in (None, found[0].domain)
            and entity_id is None
        )
        legacy: list[dict[str, Any]] = []
        warnings: list[str] = []
        if want_legacy:
            legacy, unavailable_reason = await self.list_legacy()
            if unavailable_reason:
                warnings.append(
                    "Legacy .bak backups could not be listed and are omitted: "
                    f"{unavailable_reason}"
                )
        edits_limit = max(1, limit - len(legacy)) if limit and legacy else limit
        entries = await asyncio.to_thread(
            self.list_snapshots, domain=domain, entity_id=entity_id, limit=edits_limit
        )
        entries.extend(legacy)
        if limit:
            entries = entries[:limit]
        return entries, warnings

    async def _diff_legacy(self, filename: str) -> DiffResponseText:
        handler, store = self._require_legacy()
        info = await self.read_legacy(filename)
        stored = info.get("content")
        if not isinstance(stored, str):
            stored = ""
        file_path = info.get("file_path")
        # Ambiguous/undecodable name → no trustworthy live target to diff
        # against; show the stored content as a full add (entity_missing form).
        current: Any = None
        if file_path and not info.get("path_ambiguous", True):
            current = await store.fetch_live(self._client, file_path)
        return _build_text_diff_response(
            f"{LEGACY_PREFIX}{filename}",
            handler.domain,
            file_path or filename,
            info.get("timestamp"),
            stored,
            current,
        )

    async def _restore_legacy(
        self, filename: str, *, take_safety_backup: bool = True
    ) -> dict[str, Any]:
        handler, _store = self._require_legacy()
        info = await self.read_legacy(filename)
        file_path = info.get("file_path")
        if not file_path or info.get("path_ambiguous", True):
            raise ValueError(
                f"Cannot auto-restore {filename!r}: its original path can't be "
                "unambiguously recovered from the backup filename. View it "
                "(action='view') and restore the content manually to the "
                "intended file via ha_config_set_yaml."
            )
        content = info.get("content")
        if not isinstance(content, str):
            raise ValueError(f"Legacy backup {filename!r} has no readable content")
        # Pre-restore safety: capture the file's CURRENT whole content so this
        # overwrite is itself undoable. MANDATORY (fail-closed): a legacy restore
        # overwrites the entire config file, so — unlike the per-key
        # restore_snapshot — a genuine capture failure raises MandatoryBackupError
        # and the restore never runs, matching Blocker B's "block the write when a
        # backup can't be taken" (#1579). The tool layer maps that to
        # BACKUP_CAPTURE_FAILED, exactly as the @with_auto_backup write path does.
        # A legitimate "nothing to snapshot" (target file absent) still returns
        # None and proceeds. force=True bypasses the throttle/toggle.
        safety_path: Path | None = None
        if take_safety_backup:
            safety_path = await self.maybe_snapshot(
                handler.domain,
                file_path,
                tool_name="ha_manage_backup.restore.legacy.safety",
                force=True,
                mandatory=True,
            )
        result = await handler.restore(self._client, file_path, content)
        return {
            "restored_from": f"{LEGACY_PREFIX}{filename}",
            "domain": handler.domain,
            "entity_id": file_path,
            "safety_backup": safety_path.name if safety_path else None,
            "result": result,
        }
