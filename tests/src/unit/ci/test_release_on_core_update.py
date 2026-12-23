"""Run release-on-core-update.yml's step against Core pin changes.

The workflow runs only on a push to ``master`` that moves the Core pin, so a
pull request cannot run it.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[4]
_WORKFLOW_DIR = _REPO_ROOT / ".github" / "workflows"
_CONSTANTS = _REPO_ROOT / "tests" / "test_constants.py"

# ``gh api`` prints the file its ``ref`` names; any other call is recorded.
_GH_STUB = (
    "gh() {\n"
    '  if [ "$1" = api ]; then for last; do :; done; cat "${last##*ref=}"\n'
    '  else echo "$@" > command; fi\n'
    "}\n"
)


def _workflow(name: str) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(
        (_WORKFLOW_DIR / name).read_text(encoding="utf-8")
    )
    return loaded


def _job() -> dict[str, Any]:
    job: dict[str, Any] = _workflow("release-on-core-update.yml")["jobs"]["release"]
    return job


def _constants_with_core(version: str) -> str:
    """The real constants file with its Core pin set to ``version``."""
    text, count = re.subn(
        r"(ghcr\.io/home-assistant/home-assistant:)[^\"]+",
        rf"\g<1>{version}",
        _CONSTANTS.read_text(encoding="utf-8"),
    )
    assert count == 1
    return text


def _run_step(tmp_path: Path, before: str, after: str) -> list[str] | None:
    """Run the step on a pin change; return the ``gh`` call it made, if any."""
    (step,) = _job()["steps"]
    (tmp_path / "before").write_text(before, encoding="utf-8")
    (tmp_path / "after").write_text(after, encoding="utf-8")
    subprocess.run(
        ["bash", "-c", _GH_STUB + step["run"]],
        cwd=tmp_path,
        env={**os.environ, "REPO": "owner/repo", "BEFORE": "before", "AFTER": "after"},
        check=True,
    )
    command = tmp_path / "command"
    return command.read_text(encoding="utf-8").split() if command.exists() else None


@pytest.mark.parametrize(
    ("before", "after", "releases"),
    [
        # A lexical comparison would call 2026.10 older than 2026.9.
        ("2026.9.4", "2026.10.0", True),
        ("2026.12.3", "2027.1.0", True),
        ("2026.12.0", "2026.12.1", False),
        # A reverted Core update.
        ("2026.12.0", "2026.11.3", False),
    ],
)
def test_only_a_new_monthly_core_starts_a_stable_release(
    tmp_path: Path, before: str, after: str, releases: bool
) -> None:
    """A patch or a reverted update must not release; a new month must."""
    command = _run_step(
        tmp_path, _constants_with_core(before), _constants_with_core(after)
    )

    assert (command is not None) is releases
    if command is not None:
        dispatched = next(word for word in command if word.endswith(".yml"))
        assert "workflow_dispatch" in _workflow(dispatched)[True]
        assert _job()["permissions"]["actions"] == "write"


def test_the_release_runs_on_the_branch_head_not_the_dispatch_commit() -> None:
    """The push that moves the pin also starts the dev app publish, which
    holds the master-write lock first and then moves master. A checkout
    without ``ref`` would release the commit before that, and semantic-release
    refuses to push from it."""
    checkouts = [
        step
        for job in _workflow("semver-release.yml")["jobs"].values()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/checkout@")
    ]

    assert checkouts
    for step in checkouts:
        assert step["with"].get("ref") == "${{ github.ref }}"


def test_an_unreadable_core_pin_fails_the_run(tmp_path: Path) -> None:
    """A renamed pin would otherwise end every later run green with no release."""
    with pytest.raises(subprocess.CalledProcessError):
        _run_step(tmp_path, "", _constants_with_core("2026.12.0"))
    assert not (tmp_path / "command").exists()
