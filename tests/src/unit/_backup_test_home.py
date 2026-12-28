"""An isolated developer home for backup diagnostics."""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture
def developer_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A developer's home holding a pre-#2372 backup store, and their own
    backup directory setting."""
    home = tmp_path / "home"
    legacy = home / ".local" / "share" / "ha_mcp" / "backups"
    legacy.mkdir(parents=True)
    (legacy / "existing.yaml").write_text("existing backup", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HAMCP_BACKUP_DIR", str(tmp_path / "developer-backups"))
