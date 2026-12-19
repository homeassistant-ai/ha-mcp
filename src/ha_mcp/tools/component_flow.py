"""The steps Core declares for a schema-based flow, read through the
``ha_mcp_tools`` component.

Core's flow endpoints answer one step at a time; ``flow_outline`` reads the
steps a flow declares as a mapping (most helper flows), which is how a form
after the first is known without answering the ones before it. It returns
``None`` when no component answers.
"""

from __future__ import annotations

from typing import Any

from .component_api import ask_component


async def flow_outline(
    client: Any, domain: str, flow: str
) -> list[dict[str, Any]] | None:
    """The steps Core declares for ``domain``'s ``config`` or ``options``
    flow, in Core's order; ``None`` for a flow that is not declared as a
    mapping of steps."""
    result = await ask_component(client, "flow_outline", domain=domain, flow=flow)
    steps = result.get("steps") if result and result.get("supported") else None
    if not isinstance(steps, list):
        return None
    return [step for step in steps if isinstance(step, dict)]


def steps_after(
    steps: list[dict[str, Any]], step_id: str
) -> list[tuple[dict[str, Any], bool]] | None:
    """The steps Core may show after ``step_id``, each with whether it always
    follows. Where Core picks the next step from the answers, every step not
    yet passed is listed as a candidate: the declaration does not say which
    of them the callback can return. A step Core passes without
    showing a form is followed, not listed. ``None`` when the outline does not
    hold ``step_id`` (a reconfigure step is not part of it).
    """
    by_id = {step.get("step_id"): step for step in steps}
    current = by_id.get(step_id)
    if current is None:
        return None
    later: list[tuple[dict[str, Any], bool]] = []
    seen = {step_id}
    while True:
        if current.get("next_from_answers"):
            later.extend(
                (step, False)
                for name, step in by_id.items()
                if name not in seen and _shown(step)
            )
            break
        current = by_id.get(current.get("next_step"))
        if current is None or current["step_id"] in seen:
            break
        seen.add(current["step_id"])
        if _shown(current):
            later.append((current, True))
    return later


def _shown(step: dict[str, Any]) -> bool:
    """False for a step the outline marks ``data_schema: None``: Core passes it
    without showing a form."""
    return not ("data_schema" in step and step["data_schema"] is None)
