"""Throwaway repositories for the native-contract ratchet tests: the script
loaded from scripts/, and helpers that write, grandfather, commit and check
files in a repository."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from ._ratchet_repo import commit, make_ratchet_repo

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"


def _load(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ratchet = _load("native_contract_ratchet")
TOOL = "src/ha_mcp/tools/tool_under_test.py"


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return make_ratchet_repo(tmp_path, ratchet.BASELINE_NAME)


def _write(repo: Path, files: dict[str, str]) -> None:
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", *files], cwd=repo, check=True)


def _reviewed(repo: Path) -> Any:
    path = repo / ratchet.EXCEPTIONS_NAME
    text = path.read_text("utf-8") if path.is_file() else ""
    return ratchet.Reviewed(text, [])


def _grandfather(repo: Path, files: dict[str, str]) -> None:
    """Write ``files`` and a baseline listing every finding in them that no
    exception keeps."""
    _write(repo, files)
    reviewed = _reviewed(repo)
    sources = {path: text.encode() for path, text in files.items()}
    findings = [f for f in ratchet.scan.scan(sources) if f.key not in reviewed.keys]
    _write(repo, {ratchet.BASELINE_NAME: ratchet.baseline_text(findings, reviewed)})


def _head(repo: Path) -> str:
    return (
        subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True
        )
        .stdout.decode()
        .strip()
    )


def _base(repo: Path, files: dict[str, str]) -> str:
    """Commit ``files`` with every finding in them grandfathered; return the
    commit."""
    _grandfather(repo, files)
    commit(repo)
    return _head(repo)


def _check(repo: Path, base: str, capsys: pytest.CaptureFixture[str]) -> str:
    """Run the pull-request check; return its report, empty when it passed."""
    status = ratchet.main(["--base", base], repo=repo)
    report = capsys.readouterr().err
    assert (status == 0) == (report == ""), report
    return report
