"""Manage per-process native wheel directories on the Core configuration volume."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_LOGGER = logging.getLogger(__name__)


class NativeCacheBusy(ImportError):
    """Another Core process is still preparing its native wheel directory."""


@contextmanager
def _directory_fd(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def native_directory(root: Path) -> Iterator[str]:
    """Yield a fresh directory locked to this Core process.

    Directories of Core processes that have exited are removed on the way.
    """
    import fcntl

    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _directory_fd(root) as parent_fd:
        # Serialize reclamation and creation so a new directory always has
        # an owner lock before a peer can inspect it.
        deadline = time.monotonic() + 10
        while True:
            try:
                fcntl.flock(parent_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise NativeCacheBusy(
                        "The HA-MCP native cache is busy. Reload the integration "
                        "after the other Home Assistant process releases it."
                    ) from None
                time.sleep(0.1)
        for previous in root.glob("native-*"):
            if not previous.is_dir() or previous.is_symlink():
                continue
            try:
                with _directory_fd(previous) as fd:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    shutil.rmtree(previous)
            except FileNotFoundError, BlockingIOError:
                continue
            except OSError as err:
                _LOGGER.warning(
                    "Could not reclaim stale native directory %s: %s", previous, err
                )
        temporary = tempfile.TemporaryDirectory(prefix="native-", dir=root)
        with temporary as stage, _directory_fd(Path(stage)) as owner:
            fcntl.flock(owner, fcntl.LOCK_EX)
            fcntl.flock(parent_fd, fcntl.LOCK_UN)
            try:
                yield stage
            finally:
                # A peer scanning the parent still sees our owner lock until
                # removal finishes, even if a different peer holds the parent.
                temporary.cleanup()
