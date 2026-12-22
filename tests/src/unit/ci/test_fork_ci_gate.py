"""Run the fork CI gate's Node suite and check its workflow against pr.yml."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from ._workflow_steps import job_steps

ROOT = Path(__file__).resolve().parents[4]


def _node() -> str:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is unavailable for the fork CI gate tests")
    return node


def test_fork_ci_gate_behavior() -> None:
    completed = subprocess.run(
        [_node(), "--test", "tests/js/fork-ci-gate.test.mjs"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_gate_waits_only_for_checks_a_fork_dispatch_of_pr_yml_reports() -> None:
    """A required name pr.yml lacks, or skips on a dispatch, labels every
    first pull request for good: no fork run could ever clear it."""
    script = (
        "const m = await import('./.github/fork-ci-gate/gate.mjs');"
        " console.log(JSON.stringify(m.requiredChecks));"
    )
    completed = subprocess.run(
        [_node(), "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    required = json.loads(completed.stdout)
    jobs = yaml.safe_load((ROOT / ".github/workflows/pr.yml").read_text())["jobs"]
    dispatched = {
        job["name"]
        for job in jobs.values()
        if "pull_request'" not in str(job.get("if", ""))
    }
    assert set(required) <= dispatched


def test_gate_workflow_never_checks_out_pull_request_code() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/fork-ci-gate.yml").read_text())
    assert "pull_request_target" in workflow.get("on", workflow.get(True))
    for job in workflow["jobs"].values():
        assert "steps" in job, "this test cannot see a reusable workflow's checkouts"
        for step in job_steps(job):
            if "actions/checkout" in step.get("uses", ""):
                assert (
                    step["with"]["ref"]
                    == "${{ github.event.repository.default_branch }}"
                )
                assert step["with"]["persist-credentials"] is False
