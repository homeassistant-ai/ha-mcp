"""Run hourly-tick.yml's own steps with ``gh`` and the clock replaced.

The workflow runs only from ``master``, so a pull request cannot run it.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from ._workflows import WORKFLOW_DIR, load_workflow, workflow_step

_step = partial(workflow_step, "hourly-tick.yml", "tick")

# ``gh workflow run`` and a repository dispatch record what they start and the
# token they use. The one named in FAILS fails, FAIL_TIMES times in a row. A run
# list comes from runs.json as GitHub would answer: the runs of that branch
# created since the requested moment. UNREADABLE names a workflow whose list
# GitHub does not return.
_STUB = r"""
start() {
  echo "$1 $GH_TOKEN" >> started
  [ "$1" != "$FAILS" ] || [ "$(grep -c "^$1 " started)" -gt "$FAIL_TIMES" ]
}
gh() {
  if [ "$1" = workflow ]; then start "$3"; return; fi
  local branch="" since="" query="" path=""
  while [ $# -gt 0 ]; do
    case "$1" in
      event_type=*) start "${1#event_type=}"; return ;;
      branch=*) branch=${1#branch=} ;;
      created=*) since=${1#created=>=} ;;
      --jq) query=$2 ;;
      repos/*) path=$1 ;;
    esac
    shift
  done
  case "$path" in
    "repos/owner/repo/environments/$ENVIRONMENT") jq -r "$query" environment.json; return ;;
    */actions/runs/*/jobs\?filter=all*) jq -r "$query" jobs.json; return ;;
    # GitHub answers with the latest attempt unless it is asked for all.
    */actions/runs/*/jobs*) jq '.jobs |= .[:1]' jobs.json | jq -r "$query"; return ;;
    */actions/workflows/*) ;;
    *) return 1 ;;
  esac
  local name=${path#*/workflows/}
  name=${name%.yml/runs}
  [ "$name" != "$UNREADABLE" ] || return 1
  jq --arg name "$name" --arg branch "$branch" --arg since "$since" \
    '{workflow_runs: [(.[$name] // [])[] | select(
       .created_at >= $since and ($branch == "" or .head_branch == $branch))]}' \
    runs.json | jq -r "$query"
}
date() {
  if [ "$*" = "-u +%FT%H" ]; then echo "$NOW"; else command date "$@"; fi
}
sleep() { :; }
"""


def _past_run(
    created: str,
    event: str = "repository_dispatch",
    conclusion: str | None = "success",
    branch: str = "master",
) -> dict[str, Any]:
    return {
        "id": 1,
        "created_at": created,
        "event": event,
        "conclusion": conclusion,
        "head_branch": branch,
    }


def _run(tmp_path: Path, step_id: str, **env: str) -> tuple[int, list[str]]:
    """Run a step; return its exit code and the workflows it started, with the
    token each was started with."""
    started = tmp_path / "started"
    started.write_text("", encoding="utf-8")
    environment = load_workflow("hourly-tick.yml")["jobs"]["tick"]["environment"]
    result = subprocess.run(
        ["bash", "-e", "-c", _STUB + _step(step_id)["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "GH_REPO": "owner/repo",
            "GH_TOKEN": "workflow-token",
            "APP_TOKEN": "app-token",
            "ENVIRONMENT": environment["name"],
            "FAILS": "",
            "FAIL_TIMES": "99",
            "UNREADABLE": "",
            **env,
        },
        check=False,
    )
    return result.returncode, started.read_text(encoding="utf-8").splitlines()


def _due(
    tmp_path: Path, now: str, runs: dict[str, dict[str, Any]], **env: str
) -> tuple[int, list[str]]:
    """Run the step at ``now`` (to the hour) with one past run for each workflow."""
    (tmp_path / "runs.json").write_text(
        json.dumps({workflow: [run] for workflow, run in runs.items()}),
        encoding="utf-8",
    )
    return _run(tmp_path, "due", NOW=now, **env)


def _names(started: list[str]) -> list[str]:
    return [line.split()[0] for line in started]


@pytest.fixture
def scheduled(tmp_path: Path) -> list[str]:
    """Every workflow on the schedule: all of them are due when none has run."""
    _, started = _due(tmp_path, "2027-01-04T12", {})
    return _names(started)


@pytest.mark.parametrize(
    ("workflow", "last_run", "now", "due"),
    [
        ("renovate", "2027-01-04T11:02:00Z", "2027-01-04T11", False),
        ("renovate", "2027-01-04T11:02:00Z", "2027-01-04T12", True),
        ("close-needs-info", "2027-01-03T09:20:00Z", "2027-01-04T08", False),
        ("close-needs-info", "2027-01-03T09:20:00Z", "2027-01-04T09", True),
        # Sundays: 2027-01-03 and 2027-01-10.
        ("deploy", "2027-01-03T03:20:00Z", "2027-01-09T23", False),
        ("deploy", "2027-01-03T03:20:00Z", "2027-01-10T03", True),
        ("semver-release", "2027-01-15T10:20:00Z", "2027-02-01T09", False),
        ("semver-release", "2027-01-15T10:20:00Z", "2027-02-01T10", True),
        ("semver-release", "2027-02-01T10:20:00Z", "2027-02-14T23", False),
        # A chain that was down on the 15th catches up in the next year.
        ("semver-release", "2026-12-01T10:20:00Z", "2027-01-01T03", True),
    ],
)
def test_a_workflow_is_started_once_for_each_scheduled_time(
    tmp_path: Path, workflow: str, last_run: str, now: str, due: bool
) -> None:
    """A scheduled time must be neither missed nor served twice."""
    _, started = _due(tmp_path, now, {workflow: _past_run(last_run)})

    assert (workflow in _names(started)) is due


@pytest.mark.parametrize(
    ("workflow", "event", "conclusion", "branch", "stands_in"),
    [
        # A pushed Core patch completes a release run that released nothing.
        ("semver-release", "push", "success", "master", False),
        ("semver-release", "workflow_dispatch", "success", "master", True),
        ("semver-release", "workflow_dispatch", "success", "feature", False),
        ("semver-release", "repository_dispatch", None, "master", True),
        ("semver-release", "repository_dispatch", "cancelled", "master", True),
        # A manual run may be a dry run or a part of the suite.
        ("stale-pr-takeover", "workflow_dispatch", "success", "master", False),
        # A red nightly must not run again every hour.
        ("e2e-beta-tests", "repository_dispatch", "failure", "master", True),
    ],
)
def test_only_a_run_that_did_the_scheduled_work_stands_in_for_it(
    tmp_path: Path,
    workflow: str,
    event: str,
    conclusion: str | None,
    branch: str,
    stands_in: bool,
) -> None:
    """Otherwise a release date or a nightly is silently skipped."""
    run = _past_run("2027-02-01T11:30:00Z", event, conclusion, branch)

    _, started = _due(tmp_path, "2027-02-01T12", {workflow: run})

    assert (workflow not in _names(started)) is stands_in


@pytest.mark.parametrize(
    ("attempts", "again"),
    [
        (["skipped"], True),
        (["success"], False),
        # "Re-run all jobs" skips the release job in the latest attempt.
        (["skipped", "failure"], False),
    ],
)
def test_a_failed_release_is_started_again_only_before_its_release_job(
    tmp_path: Path, attempts: list[str], again: bool
) -> None:
    """After that job the version may be tagged. A new run would find nothing to
    release and end green, and the version would never reach PyPI or Docker."""
    name = load_workflow("semver-release.yml")["jobs"]["semantic-release"]["name"]
    # Latest attempt first.
    jobs = [{"name": name, "conclusion": conclusion} for conclusion in attempts]
    (tmp_path / "jobs.json").write_text(json.dumps({"jobs": jobs}), encoding="utf-8")
    run = _past_run("2027-02-01T10:20:00Z", conclusion="failure")

    _, started = _due(tmp_path, "2027-02-01T12", {"semver-release": run})

    assert ("semver-release" in _names(started)) is again


@pytest.mark.parametrize("problem", ["FAILS", "UNREADABLE"])
def test_one_broken_workflow_does_not_hold_back_the_others(
    tmp_path: Path, scheduled: list[str], problem: str
) -> None:
    """A start GitHub refuses must not stop the rest, nor pass unseen, and a
    workflow whose runs cannot be read must not be started again every hour."""
    broken = scheduled[0]

    code, started = _due(tmp_path, "2027-01-04T12", {}, **{problem: broken})

    assert code != 0
    assert _names(started) == (scheduled if problem == "FAILS" else scheduled[1:])


def test_every_scheduled_workflow_listens_for_its_own_event(
    scheduled: list[str],
) -> None:
    """GitHub accepts an event nothing listens for, so a typo would silently
    end a schedule. A cron beside the tick would run the work twice."""
    listening = {}
    on_cron = []
    for path in WORKFLOW_DIR.glob("*.yml"):
        triggers = load_workflow(path.name)[True]
        if "repository_dispatch" in triggers:
            listening[path.stem] = triggers["repository_dispatch"]["types"]
        if "schedule" in triggers:
            on_cron.append(path.stem)

    assert listening == {workflow: [workflow] for workflow in scheduled}
    assert on_cron == ["hourly-tick"]


def test_every_scheduled_workflow_emails_the_maintainers_when_it_fails(
    scheduled: list[str],
) -> None:
    """A bot starts these runs, so GitHub itself emails nobody. The workflows
    that follow a release are started by the same bot."""
    release = load_workflow("semver-release.yml")["name"]
    names = {load_workflow(f"{workflow}.yml")["name"] for workflow in scheduled}
    followers = set()
    for path in WORKFLOW_DIR.glob("*.yml"):
        workflow = load_workflow(path.name)
        triggers = workflow[True]
        if (
            "workflow_run" in triggers
            and release in triggers["workflow_run"]["workflows"]
        ):
            followers.add(workflow["name"])
    email = load_workflow("scheduled-failure-email.yml")
    followers.remove(email["name"])
    # Left out on purpose: their failures need no maintainer.
    for gate in ("fork-ci-gate.yml", "report-gate.yml"):
        names.remove(load_workflow(gate)["name"])

    assert followers
    assert set(email[True]["workflow_run"]["workflows"]) == names | followers


def test_the_failure_emails_mention_the_same_people_and_no_team() -> None:
    """GitHub emails nobody when a bot mentions a team."""
    scheduled, tick = (
        set(re.findall(r"@[\w/-]+", workflow_step(name, "email", "email")["run"]))
        for name in ("scheduled-failure-email.yml", "hourly-tick.yml")
    )

    assert scheduled == tick
    assert scheduled
    assert not any("/" in mention for mention in scheduled)


@pytest.mark.parametrize(
    ("earlier", "emails"),
    [
        (["failure", "success", "failure"], False),
        (["failure", "failure", "success"], True),
        # A restart the chain replaced is neither a success nor a failure.
        (["failure", "cancelled", "failure", "success"], True),
        (["failure"] * 3 + ["success"], False),
        # Days later, still broken: more than one page of runs.
        (["failure"] * 122, True),
    ],
)
def test_ticks_that_keep_failing_email_the_maintainers(
    tmp_path: Path, earlier: list[str], emails: bool
) -> None:
    """One failed tick is caught up by the next; a broken one stops every
    schedule, and an email for each would be 24 a day."""
    runs = {"workflow_runs": [{"conclusion": conclusion} for conclusion in earlier]}
    (tmp_path / "runs.json").write_text(json.dumps(runs), encoding="utf-8")
    # GitHub answers with 100 runs at a time.
    stub = """gh() {
      case "$*" in
        *body=*) touch emailed; return ;;
      esac
      local page=0 pages=1
      if [[ "$*" = *--paginate* ]]; then pages=2; fi
      for ((; page < pages; page++)); do
        jq --argjson from $((page * 100)) '.workflow_runs |= .[$from:$from + 100]' \\
          runs.json | jq -r "${@: -1}"
      done
    }
    """
    step = workflow_step("hourly-tick.yml", "email", "email")
    job = load_workflow("hourly-tick.yml")["jobs"]["email"]

    subprocess.run(["bash", "-e", "-c", stub + step["run"]], cwd=tmp_path, check=True)

    assert (tmp_path / "emailed").exists() is emails
    assert job["needs"] == "tick"
    assert job["if"] == "failure()"


def test_every_schedule_is_written_in_the_form_the_step_compares() -> None:
    """Hours are compared as text: "3" sorts after "12", so the workflow would
    never count as run and would start on every tick."""
    table = _step("due")["run"].split("<<'SCHEDULE'\n")[1].split("SCHEDULE\n")[0]

    for row in table.splitlines():
        assert re.fullmatch(
            r"[\w-]+ +(\*|[01]\d|2[0-3]) +(\*|\d\d(,\d\d)*) +(\*|[0-6])", row
        ), row


def test_the_workflows_are_not_started_with_the_workflow_token(
    tmp_path: Path,
) -> None:
    """A release started with it starts nothing when it completes: the version
    would be tagged but never reach PyPI, Docker or the Marketplace."""
    _, started = _due(tmp_path, "2027-01-04T12", {})

    assert {line.split()[1] for line in started} == {"app-token"}
    assert _step("due")["env"]["APP_TOKEN"] == (
        f"${{{{ steps.{_step('app-token')['id']}.outputs.token }}}}"
    )


@pytest.mark.parametrize(
    ("rules", "continues"),
    [
        ([{"type": "branch_policy"}, {"type": "wait_timer", "wait_timer": 60}], True),
        # What GitHub creates when the environment is missing.
        ([], False),
    ],
)
def test_a_tick_without_a_wait_timer_does_not_start_the_next_one(
    tmp_path: Path, rules: list[dict[str, Any]], continues: bool
) -> None:
    """Without the timer on the environment the job waits for, the chain would
    start itself every few seconds."""
    (tmp_path / "environment.json").write_text(
        json.dumps({"protection_rules": rules}), encoding="utf-8"
    )

    code, started = _run(tmp_path, "next")

    assert (code == 0) is continues
    assert started == ["hourly-tick.yml workflow-token"] * continues


def test_one_api_error_does_not_end_the_chain(tmp_path: Path) -> None:
    """Only the delayed cron would restart it, hours later."""
    (tmp_path / "environment.json").write_text(
        json.dumps({"protection_rules": [{"type": "wait_timer", "wait_timer": 60}]}),
        encoding="utf-8",
    )

    code, started = _run(tmp_path, "next", FAILS="hourly-tick.yml", FAIL_TIMES="1")

    assert code == 0
    assert len(started) == 2


def test_a_restart_never_adds_a_second_chain() -> None:
    """Runs that do not share one group would each keep a chain going, and a
    cron run that cancels the waiting one would reset its timer."""
    concurrency = load_workflow("hourly-tick.yml")["concurrency"]

    assert "${{" not in concurrency["group"]
    assert concurrency["cancel-in-progress"] is False


def test_the_chain_and_the_due_work_do_not_depend_on_each_other() -> None:
    """A failed start of a workflow must not end the chain, and a chain that
    cannot continue must still do this hour's work."""
    first, *later = load_workflow("hourly-tick.yml")["jobs"]["tick"]["steps"]

    assert first["id"] == "next"
    assert all("!cancelled()" in step["if"] for step in later)
