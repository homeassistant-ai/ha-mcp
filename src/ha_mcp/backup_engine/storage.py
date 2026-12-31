"""Where snapshots are stored, how their files are named, and the file I/O helpers."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..utils.data_paths import get_data_dir
from .errors import InvalidBackupSnapshotError

logger = logging.getLogger(__name__)

# The names other modules import from here.
__all__ = [
    "LEGACY_PREFIX",
    "PREVIOUS_PREFIX",
    "SCHEMA_VERSION",
    "_FILENAME_RE",
    "_await_backup_io",
    "_now_iso",
    "_now_ts",
    "_snapshot_order",
    "_validate_snapshot_envelope",
    "previous_default_dir",
    "resolve_default_dir",
]


SCHEMA_VERSION = 1


def _validate_snapshot_envelope(data: dict[str, Any]) -> None:
    """Validate stored identities before selecting or dispatching a handler."""
    for key in ("domain", "entity_id", "config"):
        if key not in data:
            raise InvalidBackupSnapshotError(f"Snapshot is missing {key}")
    for key in ("domain", "entity_id"):
        if not isinstance(data[key], str) or (key == "domain" and not data[key]):
            raise InvalidBackupSnapshotError(f"Snapshot has invalid {key}")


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

# Pre-#1579 backups (``.ha_mcp_tools_backups/*.bak``) are surfaced through the
# same scope="edits" actions under a synthetic name ``legacy:<filename>``. The
# ":" never appears in a real snapshot filename (see ``_FILENAME_RE``), so the
# prefix is an unambiguous routing discriminator.
LEGACY_PREFIX = "legacy:"

# A snapshot in the pre-#2372 default folder, read on request only.
PREVIOUS_PREFIX = "previous:"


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
