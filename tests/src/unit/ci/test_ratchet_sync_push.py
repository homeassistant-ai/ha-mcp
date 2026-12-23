"""Run sync-ratchet-baselines.yml's push step against a local master.

The push job waits in the ``master-write`` group while the dev app publish
commits its version, so master has usually moved by the time it runs (#3501).
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ._ratchet_repo import commit

_WORKFLOW = (
    Path(__file__).resolve().parents[4]
    / ".github"
    / "workflows"
    / "sync-ratchet-baselines.yml"
)
# BaseLoader keeps the ``on`` key a string.
_DATA: dict[str, Any] = yaml.load(
    _WORKFLOW.read_text(encoding="utf-8"), Loader=yaml.BaseLoader
)
_BASELINES = [
    f"tests/src/unit/{name}_baseline.json"
    for name in ("module_size", "duplicate_code", "native_contract")
]
# One file per entry of the workflow's own trigger filter.
_TRIGGERS = [
    path.replace("**/*", "tests/src/file") for path in _DATA["on"]["push"]["paths"]
]
# What the dev app publish commits.
_DEV_VERSION = "homeassistant-addon-dev/config.yaml"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _commit_files(repo: Path, names: list[str], text: str) -> None:
    for name in names:
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    _git(repo, "add", *names)
    commit(repo)


def _sync_after_master_moved(tmp_path: Path, moved: str) -> tuple[str, Path]:
    """Compute on one commit, change ``moved`` on master, then run the push job."""
    remote = tmp_path / "remote"
    remote.mkdir()
    _git(remote, "init", "-q", "-b", "master")
    _commit_files(remote, [*_BASELINES, *_TRIGGERS, _DEV_VERSION], "old\n")
    base = _git(remote, "rev-parse", "HEAD").strip()

    (remote / _BASELINES[0]).write_text("lowered\n", encoding="utf-8")
    patch = _git(remote, "diff", "--binary", "--no-renames")
    (tmp_path / "ratchet-baselines.patch").write_text(patch, encoding="utf-8")
    _git(remote, "checkout", "-q", "--", ".")

    _commit_files(remote, [moved], "moved\n")
    # A push into a checked-out branch is refused.
    _git(remote, "checkout", "-q", "--detach")

    def render(text: str) -> str:
        return text.replace("${{ github.repository }}", "o/r").replace(
            "${{ needs.compute.outputs.base }}", base
        )

    steps = _DATA["jobs"]["push"]["steps"]
    (checkout,) = [s for s in steps if s.get("uses", "").startswith("actions/checkout")]
    (push,) = [s for s in steps if s.get("name") == "Verify, apply, commit, push"]
    clone = tmp_path / "clone"
    clone.mkdir()
    _git(clone, "init", "-q")
    _git(
        clone,
        "fetch",
        "-q",
        "--depth=1",
        remote.as_uri(),
        render(checkout["with"]["ref"]),
    )
    _git(clone, "checkout", "-q", "FETCH_HEAD")
    _git(
        clone,
        "config",
        f"url.{remote.as_uri()}.insteadOf",
        "https://x-access-token:t@github.com/o/r.git",
    )
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-c", render(push["run"])],
        cwd=clone,
        check=False,
        env={
            **os.environ,
            # The step must reach only the local remote.
            "GIT_ALLOW_PROTOCOL": "file",
            "RUNNER_TEMP": str(tmp_path),
            "PUSH_TOKEN": "t",
            "GITHUB_SHA": base,
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout, remote


def test_baselines_land_after_the_dev_publish_moved_master(tmp_path: Path) -> None:
    """The lowered baseline reaches master, on top of the version commit."""
    _, remote = _sync_after_master_moved(tmp_path, _DEV_VERSION)
    assert _git(remote, "show", f"master:{_BASELINES[0]}") == "lowered\n"
    assert _git(remote, "show", f"master:{_DEV_VERSION}") == "moved\n"


@pytest.mark.parametrize("moved", [*_TRIGGERS, *_BASELINES])
def test_stale_baselines_stay_off_a_master_with_newer_inputs(
    tmp_path: Path, moved: str
) -> None:
    """An entry lowered from an older file can fail master's newer one."""
    out, remote = _sync_after_master_moved(tmp_path, moved)
    assert "::warning::" in out
    assert _git(remote, "log", "-1", "--format=%s", "master") == "c\n"
