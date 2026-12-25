"""Shape pins for pr.yml's Fast Checks lane and the repo-wide setup-uv pins.

The lane folds seven required checks into one job (#2311), and its job comment
declares two invariants load-bearing: the clean-tree validators (HACS,
Hassfest) run before any step that executes PR-controlled code, and every step
after the first check carries ``if: success() || failure()`` so one red check
cannot hide another. A comment is not a gate — these tests read the workflow
YAML directly, pass on arrival, and fire only when an edit drops a clause.

The setup-uv tests are a ratchet: ``version: "latest"`` is setup-uv's default
when the key is omitted, so the 27-site pinning sweep (#2311) regresses one
copy-paste at a time unless the pinned shape is asserted. The Renovate test
executes renovate.json's matchStrings against the real workflow text because a
custom regex manager that silently stops matching freezes every pin forever
with no red check — the exact failure the pins exist to prevent.
"""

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
_PR_YML = _WORKFLOW_DIR / "pr.yml"
_AGENTS_MD = _REPO_ROOT / "AGENTS.md"

# Steps allowed to precede the validators: the checkout and the docs-size check
# (reads AGENTS.md, executes nothing from the tree). Everything else executes
# PR-controlled code.
_PRE_VALIDATOR_ALLOWLIST = {
    "(checkout)",
    "Docs Size Check",
    "HACS validation",
    "HACS validation (second try)",
    "Hassfest",
}


_IMAGE_FILES = (
    "scripts/bundle_component.py",
    "scripts/component_image.py",
    "scripts/component-image-pins.json",
)


def _fast_checks_job() -> dict[str, Any]:
    data = yaml.safe_load(_PR_YML.read_text(encoding="utf-8"))
    return data["jobs"]["fast-checks"]


def _steps() -> list[dict[str, Any]]:
    """Every step in file order, those of the ``parallel`` group included."""
    return [
        step
        for entry in _fast_checks_job()["steps"]
        for step in entry.get("parallel", [entry])
    ]


def _step_name(step: dict[str, Any]) -> str:
    return step.get("name") or "(checkout)"


def test_docs_size_check_enforces_root_instruction_budgets() -> None:
    """Workflow limits, root prose, and the current file stay synchronized."""
    step = next(step for step in _steps() if _step_name(step) == "Docs Size Check")
    run = str(step["run"])
    agents = _AGENTS_MD.read_bytes().decode("utf-8")

    assert "LC_ALL=C.UTF-8 wc -m < AGENTS.md" in run
    assert "wc -l < AGENTS.md" in run
    char_limit = re.search(r"^\s*max_chars=(\d+)$", run, re.MULTILINE)
    line_limit = re.search(r"^\s*max_lines=(\d+)$", run, re.MULTILINE)
    prose_limits = re.search(
        r"Hard limit: ([\d,]+) Unicode characters and ([\d,]+) lines",
        agents,
    )

    assert char_limit and line_limit and prose_limits
    max_chars = int(char_limit.group(1))
    max_lines = int(line_limit.group(1))
    assert (max_chars, max_lines) == tuple(
        int(value.replace(",", "")) for value in prose_limits.groups()
    )
    assert '[ "$chars" -gt "$max_chars" ]' in run
    assert '[ "$lines" -gt "$max_lines" ]' in run
    assert "::error file=AGENTS.md" in run
    assert "exit 1" in run
    assert len(agents) <= max_chars
    assert agents.count("\n") <= max_lines


def test_clean_tree_validators_precede_pr_controlled_execution() -> None:
    """ORDER IS LOAD-BEARING: uv sync runs the PR's own PEP 517 backend."""
    top_level = [_step_name(step) for step in _fast_checks_job()["steps"]]
    assert {"HACS validation", "Hassfest"} <= set(top_level), (
        "a validator inside a parallel group runs beside the group's other steps"
    )
    names = [_step_name(step) for step in _steps()]
    hassfest = names.index("Hassfest")
    hacs = names.index("HACS validation")
    assert hacs < hassfest
    for index, step in enumerate(_steps()):
        text = str(step.get("run", "")) + str(step.get("uses", ""))
        executes_tree = "uv" in text.split("#")[0] or "setup-uv" in text
        if executes_tree:
            assert index > hassfest, (
                f"step {_step_name(step)!r} executes PR-controlled code before "
                "the clean-tree validators - a PR-supplied build backend or "
                "script could rewrite the tree HACS/Hassfest certify "
                "(pr.yml ORDER IS LOAD-BEARING, Codex review on #2314)"
            )
    for name in names[: hassfest + 1]:
        assert name in _PRE_VALIDATOR_ALLOWLIST, (
            f"step {name!r} was inserted above Hassfest - only steps that "
            "execute nothing from the tree may precede the validators"
        )


def test_every_step_after_the_first_check_reports_on_a_red_run() -> None:
    """The failure-attribution requirement: one red cannot hide another."""
    steps = _steps()
    for step in steps[2:]:
        condition = str(step.get("if"))
        assert "success() || failure()" in condition and "always()" not in condition, (
            f"step {_step_name(step)!r} would be skipped after an earlier red "
            "step, hiding its own result - and `always()` is deliberately "
            "rejected so a cancelled run stops (pr.yml failure-attribution "
            "comment)"
        )


def test_a_step_that_may_fail_is_tried_again_by_one_that_fails_the_lane() -> None:
    """A step that does not fail the lane, with no second try behind it, hides
    its check: a red HACS validation would pass the pull request."""
    steps = _steps()
    for index, step in enumerate(steps):
        if not step.get("continue-on-error"):
            continue
        again = [
            later
            for later in steps[index + 1 :]
            if (later.get("uses"), later.get("with"))
            == (step.get("uses"), step.get("with"))
        ]
        assert len(again) == 1, _step_name(step)
        assert not again[0].get("continue-on-error")
        assert f"steps.{step['id']}.outcome == 'failure'" in str(again[0].get("if"))


def test_mypy_step_accumulates_instead_of_aborting() -> None:
    """Under `bash -e` the first failing tree would hide the other two."""
    mypy = next(step for step in _steps() if _step_name(step) == "Run mypy")
    run = str(mypy["run"])
    for line in run.splitlines():
        if "uv run mypy" in line:
            assert "|| status=1" in line, (
                "a mypy invocation without `|| status=1` aborts the block on "
                "its first error and hides every later tree's errors"
            )
    assert 'exit "$status"' in run


def test_pr_time_hacs_and_hassfest_survive_in_the_lane() -> None:
    """validate.yml lost its pull_request trigger; this lane is the only
    PR-time run of both validators now."""
    uses = [str(step.get("uses", "")) for step in _steps()]
    assert any(u.startswith("hacs/action@") for u in uses)
    assert any(u.startswith("home-assistant/actions/hassfest@") for u in uses)


def test_lane_timeout_matches_the_fetch_budget_docstring() -> None:
    """test_ha_constraint_alignment sizes its 60s fetch budget against this
    number; keep the two in sync."""
    assert _fast_checks_job()["timeout-minutes"] == 15


def test_only_fast_checks_groups_steps_and_only_plain_commands() -> None:
    """The other workflow tests read a job's top-level steps, so a checkout, an
    action or a pytest run inside a group would pass them unseen, and so would
    two steps that must run in order. A group in another job needs those tests
    to read it first."""
    groups = [
        (job_id, step["parallel"])
        for path in sorted(_WORKFLOW_DIR.glob("*.y*ml"))
        for job_id, job in yaml.safe_load(path.read_text(encoding="utf-8"))[
            "jobs"
        ].items()
        for step in job.get("steps", [])
        if "parallel" in step
    ]

    assert {job_id for job_id, _ in groups} == {"fast-checks"}
    for _, members in groups:
        for step in members:
            assert "uses" not in step and "pytest" not in step["run"], step["name"]


@pytest.mark.parametrize(
    ("changed", "base", "reads_image"),
    [
        ("README.md", "HEAD", False),
        ("scripts/component-image-pins.json", "HEAD", True),
        ("scripts/component_image.py", "HEAD", True),
        ("scripts/bundle_component.py", "HEAD", True),
        # The base step failed.
        ("README.md", "", True),
    ],
)
def test_an_edit_to_the_image_pins_is_compared_with_the_image(
    tmp_path: Path, changed: str, base: str, reads_image: bool
) -> None:
    """Skipping the image download must not let hand-edited pins through."""
    step = next(s for s in _steps() if "bundle_component.py" in str(s.get("run", "")))
    for name in ("README.md", *_IMAGE_FILES):
        (tmp_path / name).parent.mkdir(exist_ok=True)
        (tmp_path / name).write_text("base\n")
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    commit(tmp_path)
    (tmp_path / changed).write_text("edited\n")
    # The step's own git reads the repository; its submodule call is skipped
    # and its uv call recorded.
    stubs = (
        'git() { [ "$1" = submodule ] || command git "$@"; }\n'
        'uv() { echo "$@" > command; }\n'
    )

    subprocess.run(
        ["bash", "-e", "-c", stubs + step["run"]],
        cwd=tmp_path,
        env={**os.environ, "BASE_SHA": base},
        check=True,
    )

    command = (tmp_path / "command").read_text().split()
    assert ("--inspect-image" in command) is reads_image
    assert "--check" in command


def _setup_uv_sites() -> list[tuple[Path, dict[str, Any]]]:
    sites: list[tuple[Path, dict[str, Any]]] = []
    for path in sorted(_WORKFLOW_DIR.glob("*.yml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            continue
        for job in (data.get("jobs") or {}).values():
            if not isinstance(job, dict):
                continue
            sites.extend(
                (path, step)
                for step in job.get("steps", [])
                if isinstance(step, dict)
                and str(step.get("uses", "")).startswith("astral-sh/setup-uv")
            )
    return sites


def test_every_setup_uv_site_pins_a_full_version() -> None:
    """`latest` is setup-uv's default when `version:` is omitted - the 28th
    site reintroduces the floating-tool problem the sweep removed (#2311)."""
    sites = _setup_uv_sites()
    assert len(sites) >= 20, "the setup-uv sweep matched almost nothing"
    for path, step in sites:
        version = (step.get("with") or {}).get("version")
        assert isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version), (
            f"{path.name}: setup-uv must pin a full x.y.z version, got "
            f"{version!r} - an omitted key or 'latest' floats with uv "
            "releases and can redden CI with zero repo change"
        )


def test_renovate_matchstrings_actually_match_the_setup_uv_pins() -> None:
    """A custom regex manager that stops matching fails open: no PR, no red
    check, every pin frozen forever."""
    config = json.loads((_REPO_ROOT / "renovate.json").read_text())
    patterns = [
        re.compile(match.replace("?<", "?P<"), re.DOTALL)
        for manager in config["customManagers"]
        for match in manager["matchStrings"]
    ]
    for path, step in _setup_uv_sites():
        version = (step.get("with") or {}).get("version")
        text = path.read_text(encoding="utf-8")
        captured = {
            found.group("currentValue")
            for pattern in patterns
            for found in pattern.finditer(text)
        }
        assert version in captured, (
            f"{path.name}: no renovate.json matchString captures the pin "
            f"{version!r} - Renovate would silently never bump it"
        )


def test_renovate_groups_the_uv_pin_with_the_uv_container_image() -> None:
    """pr.yml's comment promises the setup-uv pin and the unit-tests container
    image move in one Renovate PR; only a packageRules group delivers that."""
    config = json.loads((_REPO_ROOT / "renovate.json").read_text())
    for rule in config.get("packageRules", []):
        if set(rule.get("matchDepNames", [])) >= {
            "astral-sh/uv",
            "ghcr.io/astral-sh/uv",
        }:
            assert rule.get("groupName"), "the uv rule must set a groupName"
            return
    raise AssertionError(
        "renovate.json has no packageRules entry grouping astral-sh/uv "
        "(github-releases) with ghcr.io/astral-sh/uv (docker) - the two pins "
        "would drift across separate Renovate PRs"
    )


# Each of these checks the whole repository. The unit suite runs the scripts
# only on made-up input, so this lane is what holds a pull request to them.
_REPOSITORY_CHECKS = (
    "scripts/private_test_access.py",
    "scripts/integration_stand_ins.py",
    "scripts/test_only_public_names.py",
    'scripts/module_size_ratchet.py --base "$BASE_SHA"',
    'scripts/duplicate_code_ratchet.py --base "$BASE_SHA"',
    'scripts/native_contract_ratchet.py --base "$BASE_SHA"',
)


def test_every_repository_check_runs_in_the_lane() -> None:
    """Without its step, a pull request could add a stand-in for a real
    integration, a private name reached through a string, a public name only
    the tests use, an oversized module or a copied function, and every
    required check would still pass."""
    runs = "\n".join(str(step.get("run", "")) for step in _steps())

    missing = [c for c in _REPOSITORY_CHECKS if f"uv run python {c}" not in runs]

    assert missing == []
