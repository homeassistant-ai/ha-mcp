"""Auto-backup of HA config domains before write/destructive operations.

Closes #1288. Captures per-entity pre-write state to a local directory.
Best-effort: failures log a WARNING but never block the underlying write.

Storage path resolution
-----------------------
``Settings.auto_backup_dir`` overrides; otherwise defaults to
``/data/ha_mcp_backups`` in the add-on (SUPERVISOR_TOKEN set + ``/data``
exists), else ``<data dir>/backups`` where the data dir is what
``utils.data_paths.get_data_dir`` resolves (``HA_MCP_CONFIG_DIR``,
``~/.ha-mcp``, or the tmpdir fallback). Snapshots under the pre-#2372 default
``${XDG_DATA_HOME:-~/.local/share}/ha_mcp/backups`` are read on request, as
``previous:<name>``.

File format
-----------
One YAML file per snapshot, named
``<domain>.<safe_entity_id>.<YYYYMMDD_HHMMSS>.yaml``::

    # ha_mcp_backup
    schema_version: 1
    domain: automation
    entity_id: kitchen_lights
    captured: 2026-05-21T15:30:00+00:00
    tool: ha_config_set_automation
    config:
      alias: Kitchen lights
      trigger: ...

``.recreated/`` beside the snapshots holds what ``Replacement`` records.

Domains
-------
The engine knows no backup domain. ``DomainHandler`` is the seam: a domain's
fetch, its restore and the rules in which it differs from the engine's defaults
live in that domain's module, and ``backup_handlers`` lists them.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import tempfile
import threading
import time
import weakref
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    nullcontext,
    suppress,
)
from dataclasses import KW_ONLY, dataclass, field
from datetime import UTC, datetime
from functools import cached_property
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NoReturn, NotRequired, TypedDict

import yaml  # type: ignore[import-untyped]

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.websockets.exceptions import ConnectionClosed

from .backup_diff import (
    _TEXT_KIND,
    DiffResponse,
    DiffResponseText,
    _build_diff_response,
    _build_text_diff_response,
    _compute_json_patch,
    _summarize_patch_counts,
)
from .backup_snapshot_identity import (
    listing_aliases,
    matches_listing_identity,
    might_name_multiple_stems,
)
from .backup_snapshot_identity import (
    safe_entity_id as _safe_entity_id,
)
from .client.rest_client import HomeAssistantCommandError, HomeAssistantError
from .config import get_global_settings
from .errors import ErrorCode
from .utils.config_write_lock import file_write_lock
from .utils.data_paths import get_data_dir

if TYPE_CHECKING:
    from .server import HomeAssistantSmartMCPServer

logger = logging.getLogger(__name__)

# Output cap for diff_snapshot. Bounded payload keeps the tool response
# token-friendly even when the user diffs against a freshly-rewritten
# automation. Picked to comfortably cover typical edits (a handful of
# field changes) while still cutting off pathological cases like "I
# renamed every step of a 500-step script".
_MAX_PATCH_OPS = 200

SCHEMA_VERSION = 1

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


class BulkDeleteResult(TypedDict):
    """Keep filename lists stable while explaining safe, actionable refusals."""

    deleted: list[str]
    failed: list[str]
    failure_reasons: NotRequired[dict[str, Literal["snapshot_in_use"]]]


def _validate_snapshot_envelope(data: dict[str, Any]) -> None:
    """Validate stored identities before selecting or dispatching a handler."""
    for key in ("domain", "entity_id", "config"):
        if key not in data:
            raise InvalidBackupSnapshotError(f"Snapshot is missing {key}")
    for key in ("domain", "entity_id"):
        if not isinstance(data[key], str) or (key == "domain" and not data[key]):
            raise InvalidBackupSnapshotError(f"Snapshot has invalid {key}")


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


_RESTORE_ERRORS: tuple[type[BaseException], ...] = (
    *_CAPTURE_TRANSIENT_ERRORS,
    MandatoryBackupError,
)


# Soft cap on per-entity throttle/lock tracker size. Auto-pruning kicks
# in once exceeded; protects long-running servers from unbounded growth
# while staying well above any realistic HA install (typical: dozens to
# hundreds of entities edited per session).
TRACKER_SOFT_CAP = 10_000
TRACKER_PRUNE_BATCH = 1_000

# Filename pattern: <domain>.<safe_entity_id>.<YYYYMMDD_HHMMSS>[_NN].yaml
# The middle ``.`` separators make the timestamp rsplit reliable even
# when entity_id contains dots (after sanitization, dots are kept). ``_NN``
# is the same-second sequence (see ``_publish_snapshot``): the timestamp is
# a second and the throttle defaults to 0, so a second capture of one entity
# inside that second takes the next free suffix rather than replacing the
# first. ``_`` sorts after ``.``, so a suffixed name stays newest-last.
_FILENAME_RE = re.compile(
    r"^(?P<domain>[A-Za-z0-9_]+)\."
    r"(?P<entity_id>[A-Za-z0-9._-]+)\."
    r"(?P<ts>\d{8}_\d{6})(?:_(?P<seq>\d{2}))?\.yaml$"
)

# Captures of one entity inside one second before the manager gives up on a
# free name. Two is the realistic case (a save then a delete of the same
# blueprint); the cap bounds the number of publication attempts.
_MAX_SAME_SECOND = 100

# Pre-#1579 backups (``.ha_mcp_tools_backups/*.bak``) are surfaced through the
# same scope="edits" actions under a synthetic name ``legacy:<filename>``. The
# ":" never appears in a real snapshot filename (see ``_FILENAME_RE``), so the
# prefix is an unambiguous routing discriminator.
LEGACY_PREFIX = "legacy:"
# A snapshot in the pre-#2372 default folder, read on request only.
PREVIOUS_PREFIX = "previous:"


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
        Callable[[BackupManager, Any, str], AbstractAsyncContextManager[Any]] | None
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
        Callable[[BackupManager, Any, _Snapshot], AbstractAsyncContextManager[Any]]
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


# ----------------------------- backup manager -------------------------------


def _snapshot_order(path: Path) -> tuple[str, str, str]:
    """Sort key placing snapshots in capture order, oldest first.

    Filenames cannot be compared directly: an id the sanitiser rewrote has
    two stems, and the digest stem sorts before the bare one on every name
    (``-`` < ``.``) regardless of timestamp, so by name every new capture
    would age below every pre-digest file. The parsed timestamp and the
    same-second sequence order them; the name only breaks exact ties.
    """
    m = _FILENAME_RE.match(path.name)
    if m is None:
        return ("", "", path.name)
    return (m.group("ts"), m.group("seq") or "", path.name)


def _now_ts() -> str:
    return datetime.now(UTC).strftime("%Y%m%d_%H%M%S")


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


# Add-on default. Named in the add-on option descriptions, so it stays put.
_ADDON_BACKUP_DIR = Path("/data/ha_mcp_backups")


def previous_default_dir() -> Path:
    """The non-add-on default before #2372, outside the data dir."""
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "ha_mcp" / "backups"


def resolve_default_dir() -> Path:
    """Pick a sane default backup directory for the current deployment mode.

    Add-on (Supervisor sets ``SUPERVISOR_TOKEN`` and ``/data`` exists):
    ``/data/ha_mcp_backups``. Otherwise ``backups/`` inside the data dir, the
    directory that already holds the settings and that every documented
    Docker recipe persists as the ``ha-mcp-data`` volume. The previous default,
    ``${XDG_DATA_HOME:-~/.local/share}/ha_mcp/backups``, sat outside that
    volume: under a ``read_only`` root it was EROFS, which fails the mandatory
    pre-write snapshots closed, and on a writable root the snapshots were
    discarded with the container (#2372). Snapshots left there are read with a
    ``previous:`` name; new ones are never written there.
    """
    if os.environ.get("SUPERVISOR_TOKEN") and _ADDON_BACKUP_DIR.parent.is_dir():
        return _ADDON_BACKUP_DIR
    return get_data_dir() / "backups"


# Sentinel returned by ``BackupManager._fetch_config_for_snapshot`` when there
# is nothing to snapshot — a handled transient fetch failure (already logged),
# or a None config for an entity that did not exist. Distinct from any real
# config value so the caller can tell "skip" from a genuine payload.
_SNAPSHOT_SKIP: Any = object()


async def _await_backup_io[T](operation: Callable[..., T], *args: Any) -> T:
    """Keep backup locks/pins until executor I/O settles, even after cancellation."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args))
    cancelled: asyncio.CancelledError | None = None
    # Cancelling the await cannot stop its executor thread, and releasing the
    # caller's lock early would let another capture reserve the same filename.
    # asyncio.wait never cancels the worker and, unlike a cancelled shield on
    # the Python 3.14.4 the unit tests run, leaves nothing for the loop's error handler.
    while not worker.done():
        try:
            await asyncio.wait({worker})
        except asyncio.CancelledError as err:
            cancelled = err
    if cancelled is None:
        return worker.result()
    if not worker.cancelled() and (failure := worker.exception()) is not None:
        logger.warning("Backup I/O failed after cancellation", exc_info=failure)
    raise cancelled


def _require_restore_safety(path: Path) -> None:
    """Check the recovery file after its restore pin closes the deletion race."""
    if not path.is_file():
        raise MandatoryBackupError(
            "The safety snapshot disappeared before restore; no changes were applied",
            safe_detail="safety snapshot disappeared",
        )


@dataclass
class _EntryAdmissionState:
    """Event-loop coordination survives settings-driven manager replacements."""

    admissions: dict[asyncio.Task[Any], bool] = field(default_factory=dict)
    restore_owner: asyncio.Task[Any] | None = None
    restores_waiting: int = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    restore_entity_id: str | None = None


class BackupManager:
    """Per-entity snapshot manager. One instance per server, cached on client."""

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

    # ----- capture -------------------------------------------------------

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

    def _normalized_id(self, domain: str, entity_id: str) -> str:
        handler = self.handler_for(domain)
        if handler is None or handler.normalize_id is None:
            return entity_id
        return handler.normalize_id(entity_id)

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
                        "Check the auto-backup directory's permissions and "
                        "free space, or set HAMCP_BACKUP_DIR to a writable "
                        "path",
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
                        "Free up disk space, or delete old snapshots via "
                        "ha_manage_backup(scope='edits', action='delete')",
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


# --------------------------- attach to client -------------------------------


def get_backup_manager(client: Any, settings: Any) -> BackupManager:
    """Get-or-create the singleton BackupManager attached to ``client``.

    Stored on the client object so tools that share a client share one
    manager (and one set of per-entity locks). Rebuilds when the
    ``settings`` object identity differs from the cached manager's —
    runtime env-var changes that reset the global settings singleton
    (see ``config.reset_global_settings``) yield a fresh ``settings``
    instance, which forces a manager rebuild so new settings take effect.
    Active guards, capture locks and restore pins survive that replacement.
    """
    mgr = getattr(client, "_auto_backup_manager", None)
    if not isinstance(mgr, BackupManager) or mgr._settings is not settings:
        previous = mgr
        mgr = BackupManager(settings, client)
        if isinstance(previous, BackupManager):
            mgr._entry_admission_state = previous._entry_admission_state
            mgr._entry_write_locks = previous._entry_write_locks
            mgr._entry_write_owners = previous._entry_write_owners
            mgr._locks = previous._locks
            mgr._protected_snapshot_names = previous._protected_snapshot_names
            mgr._snapshot_pin_lock = previous._snapshot_pin_lock
        # The one link to the domains, which import this module.
        from .backup_handlers import register_default_handlers

        register_default_handlers(mgr)
        try:
            client._auto_backup_manager = mgr
        except AttributeError, TypeError:
            # Read-only client (e.g. a slotted mock) — manager still works,
            # just isn't cached.
            pass
    return mgr


def backup_manager_for_server(
    server: HomeAssistantSmartMCPServer | None,
) -> BackupManager | None:
    """Resolve the edit-backup manager shared by settings routes."""
    settings = get_global_settings()
    client = getattr(server, "client", None)
    return get_backup_manager(client, settings) if client is not None else None
