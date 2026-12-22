"""The steps of a workflow job, for the tests that scan workflows."""

from typing import Any


def job_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's steps in file order, those inside a ``parallel`` group included.

    For a scan that must not miss a step: ``job["steps"]`` hides a group's
    members. The members run at the same time, so a test of the order of two
    steps reads ``job["steps"]``."""
    return [
        step
        for entry in job.get("steps") or []
        for step in entry.get("parallel", [entry])
    ]
