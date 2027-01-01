"""Read this repository's GitHub workflows."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

WORKFLOW_DIR = Path(__file__).resolve().parents[4] / ".github" / "workflows"


def load_workflow(name: str) -> dict[Any, Any]:
    """The parsed workflow file; YAML reads its ``on`` key as ``True``."""
    loaded: dict[Any, Any] = yaml.safe_load(
        (WORKFLOW_DIR / name).read_text(encoding="utf-8")
    )
    return loaded


def workflow_step(name: str, job: str, step_id: str) -> dict[str, Any]:
    """The step with this id in a job of the workflow."""
    steps = load_workflow(name)["jobs"][job]["steps"]
    (step,) = (step for step in steps if step.get("id") == step_id)
    return step
