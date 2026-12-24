"""Run semver-release.yml's own steps for a release on a new monthly Core.

The workflow runs on a schedule, on a push to ``master`` that changes the Core
pin, or on a dispatch, so a pull request cannot run it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from ._ratchet_repo import commit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_WORKFLOW_DIR = _REPO_ROOT / ".github" / "workflows"
_CONSTANTS = _REPO_ROOT / "tests" / "test_constants.py"

# ``gh api`` prints the file its ``ref`` names.
_GH_STUB = 'gh() { for last; do :; done; cat "${last##*ref=}"; }\n'


def _workflow(name: str) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load(
        (_WORKFLOW_DIR / name).read_text(encoding="utf-8")
    )
    return loaded


def _resolve_step(step_id: str) -> dict[str, Any]:
    steps = _workflow("semver-release.yml")["jobs"]["resolve"]["steps"]
    (step,) = (step for step in steps if step.get("id") == step_id)
    return step


def _constants_with_core(version: str) -> str:
    """The real constants file with its Core pin set to ``version``."""
    text, count = re.subn(
        r"(ghcr\.io/home-assistant/home-assistant:)[^\"]+",
        rf"\g<1>{version}",
        _CONSTANTS.read_text(encoding="utf-8"),
    )
    assert count == 1
    return text


def _run_core_step(tmp_path: Path, before: str, after: str) -> list[str]:
    """Run the step on a pushed pin change; return the outputs it set."""
    (tmp_path / "before").write_text(before, encoding="utf-8")
    (tmp_path / "after").write_text(after, encoding="utf-8")
    output = tmp_path / "output"
    output.touch()
    subprocess.run(
        ["bash", "-c", _GH_STUB + _resolve_step("core")["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "REPO": "owner/repo",
            "BEFORE": "before",
            "AFTER": "after",
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
    )
    return output.read_text(encoding="utf-8").split()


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
    outputs = _run_core_step(
        tmp_path, _constants_with_core(before), _constants_with_core(after)
    )

    assert outputs == ([] if releases else ["release=false"])


def test_a_push_that_is_not_a_new_monthly_core_starts_no_release_job() -> None:
    """Every push that changes the constants file starts a run; only the pin
    check keeps a Core patch from being released on the spot."""
    workflow = _workflow("semver-release.yml")
    step = _resolve_step("core")
    gated = [
        job["if"] for job in workflow["jobs"].values() if job.get("needs") == "resolve"
    ]

    assert len(gated) > 1
    assert set(gated) == {"needs.resolve.outputs.release != 'false'"}
    assert workflow["jobs"]["resolve"]["outputs"]["release"] == (
        f"${{{{ steps.{step['id']}.outputs.release }}}}"
    )
    # The step reads the file whose pushes start the run.
    for path in workflow[True]["push"]["paths"]:
        assert (_REPO_ROOT / path) == _CONSTANTS
        assert path in step["run"]


def test_a_pushed_pin_is_read_at_the_head_the_run_releases() -> None:
    """A run can wait behind another master writer while a later push reverts
    the pin; the run releases the branch head, so that is where the month
    has to be new."""
    steps = _workflow("semver-release.yml")["jobs"]["resolve"]["steps"]
    ids = [step.get("id") for step in steps]

    assert ids.index("head") < ids.index("core")
    assert _resolve_step("core")["env"]["AFTER"] == "${{ steps.head.outputs.sha }}"


def test_a_scheduled_or_manual_run_does_not_read_the_pin() -> None:
    """Only a push has a commit before it to compare the pin with."""
    assert _resolve_step("core")["if"] == "github.event_name == 'push'"


def _release_job_steps() -> dict[str, list[dict[str, Any]]]:
    jobs = _workflow("semver-release.yml")["jobs"]
    return {job_id: job.get("steps", []) for job_id, job in jobs.items()}


def _is_checkout(step: dict[str, Any]) -> bool:
    return str(step.get("uses", "")).startswith("actions/checkout@")


def _is_moved_branch_guard(step: dict[str, Any]) -> bool:
    return "CHECKED_SHA" in step.get("env", {})


def _moved_branch_guard() -> dict[str, Any]:
    (guard,) = filter(_is_moved_branch_guard, _release_job_steps()["semantic-release"])
    return guard


def test_the_release_never_runs_on_the_commit_that_started_the_run() -> None:
    """The push that moves the pin also starts the dev app publish, which
    holds the master-write lock first and then moves master. A checkout
    without ``ref`` would release the commit before that, and semantic-release
    refuses to push from it."""
    refs = {
        job_id: step.get("with", {}).get("ref")
        for job_id, steps in _release_job_steps().items()
        for step in steps
        if _is_checkout(step)
    }

    # semantic-release pushes from a branch; a commit checkout is detached.
    assert refs["semantic-release"] == "${{ github.ref }}"
    assert all(refs.values())


def test_the_release_is_the_revision_the_checks_saw() -> None:
    """A pull request merged between the checks and the release must not be
    released on checks that never saw it: a forced patch would cover a
    breaking change. Each job checks out the branch on its own, so each one
    compares it with the same revision before it does anything else."""
    guards: list[dict[str, Any]] = []
    for steps in _release_job_steps().values():
        for index, step in enumerate(steps):
            if _is_checkout(step):
                guards.append(steps[index + 1])

    assert len(guards) > 1
    assert all(_is_moved_branch_guard(guard) for guard in guards)
    assert len({guard["run"] for guard in guards}) == 1
    # The revision the resolve job read, not one each job could read anew.
    assert {guard["env"]["CHECKED_SHA"] for guard in guards} == {
        "${{ needs.resolve.outputs.sha }}"
    }


def _commits(repo: Path, count: int) -> list[str]:
    """Make ``repo`` a repository with ``count`` commits; return them oldest first."""
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    for index in range(count):
        (repo / f"file{index}").write_text("content", encoding="utf-8")
        subprocess.run(["git", "add", f"file{index}"], cwd=repo, check=True)
        commit(repo)
    return _git(repo, "rev-list", "--reverse", "HEAD").split()


def _git(repo: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments], cwd=repo, check=True, capture_output=True, text=True
    )
    return result.stdout.strip()


def test_the_run_resolves_the_branch_head_not_the_commit_that_started_it(
    tmp_path: Path,
) -> None:
    """A run that queued behind another master writer starts on a commit the
    branch has left; the release must be the branch head."""
    started, head = _commits(tmp_path, 2)
    resolve = _workflow("semver-release.yml")["jobs"]["resolve"]
    step = _resolve_step("head")
    output = tmp_path.with_suffix(".output")

    subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_SERVER_URL": str(tmp_path.parent),
            "GITHUB_REPOSITORY": tmp_path.name,
            "GITHUB_REF": _git(tmp_path, "symbolic-ref", "HEAD"),
            "GITHUB_SHA": started,
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
    )

    assert output.read_text(encoding="utf-8").split() == [f"sha={head}"]
    assert resolve["outputs"]["sha"] == f"${{{{ steps.{step['id']}.outputs.sha }}}}"


@pytest.mark.parametrize(
    ("tags", "superseded"),
    [
        ([], False),
        # Every master commit is inside the dev pre-release tag built from it.
        (["v10.0.0.dev7"], False),
        (["v10.0.0.dev7", "v1.0.0"], True),
    ],
)
def test_a_run_whose_commit_another_run_released_does_not_release_again(
    tmp_path: Path, tags: list[str], superseded: bool
) -> None:
    """The mirror finds a run's release as the first stable tag that holds the
    commit that started the run. A second release from a run that queued
    behind the first would never reach the Marketplace."""
    started, head = _commits(tmp_path, 2)
    for tag in tags:
        _git(tmp_path, "tag", tag, head)
    steps = {step.get("id"): step for step in _release_job_steps()["check-changes"]}
    output = tmp_path.with_suffix(".output")
    output.touch()

    subprocess.run(
        ["bash", "-e", "-c", steps["superseded"]["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_SHA": started,
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_OUTPUT": str(output),
        },
        check=True,
    )

    assert output.read_text(encoding="utf-8").split() == ["tag=v1.0.0"] * superseded
    assert steps["check"]["if"] == "steps.superseded.outputs.tag == ''"


# ``gh api`` answers for the attempts of run 1 of owner/repo that have a file,
# and fails for any other repository, run or attempt.
_ATTEMPTS_STUB = """gh() {
  for last; do :; done
  case "$2" in
    repos/owner/repo/actions/runs/1/attempts/*) ;;
    *) return 1 ;;
  esac
  attempt=${2#*/attempts/}
  jq -r "$last" "attempt-${attempt%%/*}.json"
}
"""


@pytest.mark.parametrize(
    ("earlier_attempts", "fails"),
    [
        (["success"], True),
        # The job pushes the tag before its later steps can fail.
        (["failure"], True),
        (["skipped"], False),
        # The attempt before the last one is not the only one that counts.
        (["success", "skipped"], True),
    ],
)
def test_a_full_rerun_fails_only_when_this_run_released(
    tmp_path: Path, earlier_attempts: list[str], fails: bool
) -> None:
    """Rerunning every job of a run that released would skip the release, the
    app build and the publish and still end green, so that rerun fails; a
    rerun of only the failed jobs keeps the release job's result. A rerun of
    a run that never ran its release job, whose commit another run released
    since, has nothing to do and still skips."""
    started, head = _commits(tmp_path, 2)
    _git(tmp_path, "tag", "v1.0.0", head)
    for number, conclusion in enumerate(earlier_attempts, start=1):
        jobs = {"jobs": [{"name": "Semantic Release", "conclusion": conclusion}]}
        (tmp_path / f"attempt-{number}.json").write_text(
            json.dumps(jobs), encoding="utf-8"
        )
    steps = {step.get("id"): step for step in _release_job_steps()["check-changes"]}
    output = tmp_path.with_suffix(".output")
    output.touch()

    result = subprocess.run(
        ["bash", "-e", "-c", _ATTEMPTS_STUB + steps["superseded"]["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GITHUB_SHA": started,
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "1",
            "GITHUB_RUN_ATTEMPT": str(len(earlier_attempts) + 1),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert (result.returncode != 0) is fails, result.stderr
    # A failure is the guard's own, not the stub refusing a wrong endpoint.
    assert ("::error::" in result.stdout) is fails
    outputs = output.read_text(encoding="utf-8").split()
    assert outputs == ([] if fails else ["tag=v1.0.0"])


@pytest.mark.parametrize("moved", [False, True])
def test_a_branch_that_moved_since_the_run_started_stops_the_release(
    tmp_path: Path, moved: bool
) -> None:
    """A job checks out the branch, which may be ahead of the resolved commit."""
    first = _commits(tmp_path, 2 if moved else 1)[0]

    result = subprocess.run(
        ["bash", "-e", "-c", _moved_branch_guard()["run"]],
        cwd=tmp_path,
        env={**os.environ, "CHECKED_SHA": first},
        check=False,
    )

    assert (result.returncode != 0) is moved


def test_an_unreadable_core_pin_fails_the_run(tmp_path: Path) -> None:
    """A renamed pin would otherwise end every later push run green with no release."""
    with pytest.raises(subprocess.CalledProcessError):
        _run_core_step(tmp_path, "", _constants_with_core("2026.12.0"))


def _released_step() -> dict[str, Any]:
    steps = _workflow("release-publish.yml")["jobs"]["prepare"]["steps"]
    (step,) = (step for step in steps if step.get("id") == "released")
    return step


@pytest.mark.parametrize(
    ("jobs", "publishes"),
    [
        ([{"name": "Semantic Release", "conclusion": "success"}], True),
        # A pushed Core patch, or a schedule with nothing to release.
        ([{"name": "Semantic Release", "conclusion": "skipped"}], False),
        ([{"name": "Resolve the revision to release", "conclusion": "success"}], False),
    ],
)
def test_a_run_that_released_nothing_publishes_nothing(
    tmp_path: Path, jobs: list[dict[str, str]], publishes: bool
) -> None:
    """Every push that changes the constants file completes a SemVer Release
    run with success. Publishing after one that released nothing rebuilds the
    existing version's image and moves ``:stable`` and ``:latest`` to it."""
    (tmp_path / "jobs.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    output = tmp_path / "output"
    output.touch()
    # ``gh api`` records the path it is asked for and answers from the file.
    stub = 'gh() { echo "$2" > path; for last; do :; done; jq -r "$last" jobs.json; }\n'

    subprocess.run(
        ["bash", "-e", "-c", stub + _released_step()["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "RUN_ID": "1",
            "RUN_ATTEMPT": "3",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_STEP_SUMMARY": os.devnull,
        },
        check=True,
    )

    # A rerun of a run that released skips the release job; the run's own
    # attempt is the one that says whether it released.
    path = (tmp_path / "path").read_text(encoding="utf-8")
    assert "/actions/runs/1/attempts/3/jobs" in path

    outputs = output.read_text(encoding="utf-8").split()
    assert outputs == ([] if publishes else ["skip=true"])


def test_an_unreadable_job_list_fails_the_publish_run(tmp_path: Path) -> None:
    """Neither publishing nor skipping in silence is safe when the run's jobs
    cannot be read; a failed run is seen and can be dispatched again."""
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run(
            ["bash", "-e", "-c", "gh() { return 1; }\n" + _released_step()["run"]],
            cwd=tmp_path,
            env={
                **os.environ,
                "RUN_ID": "1",
                "RUN_ATTEMPT": "1",
                "GITHUB_REPOSITORY": "owner/repo",
                # Writable, so that a swallowed API failure ends the step with
                # success instead of failing on the write.
                "GITHUB_OUTPUT": str(tmp_path / "output"),
                "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
            },
            check=True,
        )


def test_the_publish_gate_follows_the_job_that_releases() -> None:
    """The gate finds the release job by its display name; a rename on one
    side would stop every stable release from reaching PyPI and Docker."""
    prepare = _workflow("release-publish.yml")["jobs"]["prepare"]
    version = next(step for step in prepare["steps"] if step.get("id") == "version")
    (name,) = re.findall(r'\.name == "([^"]+)"', _released_step()["run"])
    release_jobs = _workflow("semver-release.yml")["jobs"]

    assert name == release_jobs["semantic-release"]["name"]
    # The rerun check in the release workflow finds the job the same way.
    guard = next(
        step
        for step in release_jobs["check-changes"]["steps"]
        if step.get("id") == "superseded"
    )
    assert re.findall(r'\.name == "([^"]+)"', guard["run"]) == [name]
    assert version["if"] == "steps.released.outputs.skip != 'true'"
    # A manual dispatch has no triggering run and still publishes.
    assert _released_step()["if"] == "github.event_name == 'workflow_run'"
