"""The steps of a workflow job, for the tests that scan workflows."""

from typing import Any


def job_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's steps in file order, those inside a ``parallel`` group included.

    A scan of ``job["steps"]`` itself passes over a group's members."""
    return [
        step
        for entry in job.get("steps") or []
        for step in entry.get("parallel", [entry])
    ]
