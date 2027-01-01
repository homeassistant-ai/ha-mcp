"""The manager's state, its backup folder, its domains and the write guards."""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from collections import Counter
from collections.abc import AsyncIterator
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    nullcontext,
)
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

from .handlers import DomainHandler, HandlerFamily
from .storage import _await_backup_io, resolve_default_dir

logger = logging.getLogger(__name__)


@dataclass
class _EntryAdmissionState:
    """Event-loop coordination survives settings-driven manager replacements."""

    admissions: dict[asyncio.Task[Any], bool] = field(default_factory=dict)
    restore_owner: asyncio.Task[Any] | None = None
    restores_waiting: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    restore_entity_id: str | None = None


class BackupManagerBase:
    """State and lookups the capture, store and restore parts share."""

    def __init__(self, settings: Any, client: Any) -> None:
        self._settings = settings
        self._client = client
        self._handlers: dict[str, DomainHandler] = {}
        self._families: list[HandlerFamily] = []
        # Throttle tracker: maps "domain:entity_id" -> monotonic-time of
        # the last successful capture. Auto-pruned past TRACKER_SOFT_CAP
        # so a long-running server editing many distinct entities cannot
        # leak memory through this dict.
        self._last_snapshot: dict[str, float] = {}
        # Per-key locks serialize fetch+write for the same entity, so
        # two concurrent writes to the same automation can't race and
        # produce duplicate snapshots within the throttle window. Kept
        # for the manager's lifetime — each lock is tiny (~64 bytes);
        # removing a lock while another task is awaiting it would race.
        self._locks: dict[str, asyncio.Lock] = {}
        self._entry_write_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._entry_write_owners: dict[str, asyncio.Task[Any]] = {}
        self._entry_admission_state = _EntryAdmissionState()
        self._entry_identity_cache: dict[
            str, tuple[tuple[int, int, int, int, int], str | None]
        ] = {}
        self._entry_identity_lock = threading.Lock()
        self._protected_snapshot_names: Counter[str] = Counter()
        self._snapshot_pin_lock = threading.Lock()
        self._init_dir_error: str | None = None
        self._directory_checked = False
        self._directory_check_lock = asyncio.Lock()

    # ----- configuration -------------------------------------------------

    @cached_property
    def _dir(self) -> Path:
        return self._resolve_dir()

    def _resolve_dir(self) -> Path:
        configured = (getattr(self._settings, "auto_backup_dir", "") or "").strip()
        # A disabled write still needs coordination, but must not create storage.
        # Status checks and captures initialize storage in the backup I/O executor.
        return Path(configured).expanduser() if configured else resolve_default_dir()

    @property
    def backup_dir(self) -> Path:
        return self._dir

    @property
    def enabled(self) -> bool:
        """Configured enablement after the latest directory check or capture.

        Status callers await ``ensure_directory_ready`` before reading this
        property; construction and this property do not initialize storage.
        """
        if self._init_dir_error is not None:
            return False
        return bool(getattr(self._settings, "enable_auto_backup", False))

    @property
    def init_dir_error(self) -> str | None:
        """Failure from the latest directory check or capture, if any."""
        return self._init_dir_error

    async def ensure_directory_ready(self) -> None:
        """Probe enabled storage off-loop and retry failed initialization."""
        if not getattr(self._settings, "enable_auto_backup", False):
            return
        async with self._directory_check_lock:
            if not self._directory_checked or self._init_dir_error is not None:
                await _await_backup_io(self._check_directory)

    def _check_directory(self) -> None:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
        except OSError as err:
            self._init_dir_error = f"{type(err).__name__}: {err}"
            logger.warning(
                "Auto-backup: directory unavailable: %s", self._init_dir_error
            )
        else:
            self._init_dir_error = None
        finally:
            self._directory_checked = True

    @property
    def throttle_seconds(self) -> int:
        return max(
            0, int(getattr(self._settings, "auto_backup_throttle_minutes", 0)) * 60
        )

    @property
    def retain_per_entity(self) -> int:
        return max(
            1, int(getattr(self._settings, "auto_backup_retain_per_entity", 100))
        )

    # ----- handler registration ------------------------------------------

    def register(self, handler: DomainHandler) -> None:
        self._handlers[handler.domain] = handler

    def register_family(self, family: HandlerFamily) -> None:
        self._families.append(family)

    def handler_for(self, domain: str) -> DomainHandler | None:
        if (registered := self._handlers.get(domain)) is not None:
            return registered
        built = (family.handler(domain) for family in self._families)
        return next((handler for handler in built if handler is not None), None)

    async def supported_domains(self) -> list[str]:
        """Registered domains and those the families name on this installation."""
        named = [*self._handlers]
        for family in self._families:
            named.extend(await family.domains(self._client))
        return [
            *sorted(named),
            *(family.placeholder for family in self._families if family.placeholder),
        ]

    def write_guard(
        self, domain: str, entity_id: str
    ) -> AbstractAsyncContextManager[Any]:
        """What a tool's write to ``domain:entity_id`` and its capture hold."""
        handler = self.handler_for(domain) if entity_id else None
        if handler is None or handler.write_guard is None:
            return nullcontext()
        return handler.write_guard(self, self._client, entity_id)

    def _stored_ids(self, entity_id: str, domain: str | None) -> tuple[str, ...]:
        """The stored ids ``entity_id`` stands for in a ``domain`` snapshot;
        ``domain`` None means a listing across every domain."""
        handlers = (
            self._handlers.values() if domain is None else [self.handler_for(domain)]
        )
        found = [
            stored
            for handler in handlers
            if handler is not None and handler.stored_ids is not None
            for stored in handler.stored_ids(entity_id)
        ]
        if domain is None or not found:
            found.insert(0, entity_id)
        return tuple(dict.fromkeys(found))

    @asynccontextmanager
    async def _config_entry_admission(self, exclusive: bool) -> AsyncIterator[None]:
        """Drain guarded writes before a restore can expose an unknown new ID.

        Ordinary writes remain parallel across entries. Exclusive restores pause
        them server-wide until creation, renaming and verification finish: the
        replacement can be visible before the create response gives us its ID.
        Admission precedes entry locking so already queued writes can drain.
        All state belongs to the server event loop; cleanup never awaits.
        """
        task = asyncio.current_task()
        assert task is not None
        state = self._entry_admission_state
        if task in state.admissions:
            if exclusive and not state.admissions[task]:
                raise RuntimeError(
                    "Cannot start an exclusive restore inside an entry write"
                )
            yield
            return
        if exclusive:
            state.restores_waiting += 1
            try:
                while state.admissions:
                    state.changed.clear()
                    await state.changed.wait()
                state.restore_owner = task
            finally:
                state.restores_waiting -= 1
                state.changed.set()
        else:
            if state.restore_owner or state.restores_waiting:
                logger.info(
                    "Auto-backup: config-entry write waiting for an exclusive restore (%s)",
                    state.restore_entity_id or "awaiting admission",
                )
            while state.restore_owner or state.restores_waiting:
                state.changed.clear()
                await state.changed.wait()
        state.admissions[task] = exclusive
        try:
            yield
        finally:
            del state.admissions[task]
            if exclusive:
                state.restore_owner = None
                state.restore_entity_id = None
            state.changed.set()

    @asynccontextmanager
    async def config_entry_write_guard(
        self, entity_id: str, *, exclusive: bool = False
    ) -> AsyncIterator[None]:
        """Serialize entry writes; an exclusive restore also reserves admission."""
        async with self._config_entry_admission(exclusive):
            task = asyncio.current_task()
            assert task is not None
            if exclusive:
                self._entry_admission_state.restore_entity_id = entity_id
            if self._entry_write_owners.get(entity_id) is task:
                yield
                return
            lock = self._entry_write_locks.setdefault(entity_id, asyncio.Lock())
            async with lock:
                self._entry_write_owners[entity_id] = task
                try:
                    yield
                finally:
                    del self._entry_write_owners[entity_id]

    def _normalized_id(self, domain: str, entity_id: str) -> str:
        handler = self.handler_for(domain)
        if handler is None or handler.normalize_id is None:
            return entity_id
        return handler.normalize_id(entity_id)
