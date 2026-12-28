"""Drive the deprecated stdio entry point with controlled stdin and exit handling."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

import pytest

from ha_mcp.__main__ import main, reset_main_runtime
from tests.src.unit._graceful_shutdown_core import EntryPoints as HTTPEntryPoints
from tests.src.unit._graceful_shutdown_core import (
    InProcessServer,
    signal_handlers_restored,
)

from ._stdio_sidecar_core import data_dir as data_dir


@dataclass
class EntryPoints(HTTPEntryPoints):
    """Runs the Local stdio entry point in this process.

    ``stdin`` is what the stdio entry point finds on fd 0 (a pipe, as an MCP
    client connects it, unless a test sets another); ``exits`` the codes it
    force-exits with, after which ``after_exit`` runs if set.
    """

    stdin: IO[str] | None
    exits: list[int] = field(default_factory=list)
    after_exit: Callable[[], None] | None = None

    def force_exit(self, code: int) -> None:
        self.exits.append(code)
        if self.after_exit is not None:
            self.after_exit()

    def stdio(self, server: InProcessServer, *args: str) -> None:
        """Run ``ha-mcp *args`` serving ``server``."""
        self.install(server)
        self.monkeypatch.setattr(sys, "argv", ["ha-mcp", *args])
        self.monkeypatch.setattr(sys, "stdin", self.stdin)
        self.monkeypatch.setattr("ha_mcp.__main__.force_exit", self.force_exit)
        with signal_handlers_restored():
            main()


@pytest.fixture
def entry_points(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[EntryPoints]:
    """The entry points, configured for a standard install with the settings UI off."""
    monkeypatch.setenv("HOMEASSISTANT_URL", "http://homeassistant.invalid:8123")
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", "test-token")
    monkeypatch.setenv("HA_MCP_DISABLE_SETTINGS_UI", "1")
    for name in ("MCP_HOST", "MCP_PORT", "MCP_SECRET_PATH"):
        monkeypatch.delenv(name, raising=False)
    read_fd, write_fd = os.pipe()
    with os.fdopen(read_fd) as stdin:
        try:
            yield EntryPoints(monkeypatch, stdin)
        finally:
            os.close(write_fd)
            reset_main_runtime()
