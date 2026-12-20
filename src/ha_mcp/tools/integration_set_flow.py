"""The flow modes of ``ha_set_integration``, one step per call.

An integration's setup flow (``domain``), an entry's options flow
(``entry_id``), its reconfigure flow (``reconfigure=True``) and its reauth flow
(``entry_id`` with that flow's ``flow_id``) are driven through
``integration_flow_steps``: Home Assistant's step is returned whatever its
type, and what Core refuses is refused by Core.
"""

from __future__ import annotations

from typing import Any, cast, get_args

from .config_entry_flow import refuse_component_entry
from .config_flows_in_progress import read_flows_in_progress
from .helpers import validate_identifier_not_empty
from .integration_flow_steps import (
    FlowKind,
    FlowOutcome,
    FlowTarget,
    abort_flow,
    advance_flow,
    options_target,
    reconfigure_target,
    step_response,
    unsent_answers_warning,
)

Answers = dict[str, Any] | list[dict[str, Any]] | None

# How a caller continues a flow that appeared during the call (new_flows).
_CONTINUE_NEW_FLOWS = (
    " Another flow appeared in Home Assistant while this call ran, listed in "
    "new_flows with its manager, handler and flow_id. Home Assistant does not "
    "say which flow this one handed over to: same_target marks a flow of this "
    "integration or entry, and one with same_target false may be a discovery or another "
    "caller's flow. Continue one with its flow_id, by "
    "manager: config with ha_set_integration and the integration's domain (a "
    "new entry), or that entry's entry_id (its reauth flow; reconfigure=True "
    "for its reconfigure flow); options with ha_set_integration and that "
    "entry_id; subentries with ha_config_set_helper(helper_type="
    "'config_subentry'), that entry_id and the subentry type. Or continue it "
    "in Home Assistant's UI."
)


async def _entry_target(client: Any, entry_id: str, flow_id: str | None) -> FlowTarget:
    """The entry's options flow, or the flow ``flow_id`` when Core lists it as
    opened for this entry (a reauth flow, which Core opens itself), of the
    kind Core recorded as its source."""
    flows = await read_flows_in_progress(client) if flow_id else None
    flow = next((f for f in flows or [] if f.get("flow_id") == flow_id), {})
    context = flow.get("context") or {}
    source = context.get("source")
    if context.get("entry_id") == entry_id and source in get_args(FlowKind):
        handler = flow.get("handler")
        refuse_component_entry(handler, action="re-authenticate", entry_id=entry_id)
        return FlowTarget(
            cast(FlowKind, source),
            handler if isinstance(handler, str) else None,
            entry_id,
        )
    return await options_target(client, entry_id)


async def set_flow_target(
    client: Any,
    *,
    domain: str | None,
    entry_id: str | None,
    reconfigure: bool,
    flow_id: str | None,
) -> FlowTarget:
    if domain is not None:
        validate_identifier_not_empty(
            domain,
            "domain",
            suggestions=["Pass the integration domain, e.g. 'workday'"],
        )
        domain = domain.strip().lower()
        refuse_component_entry(domain, action="add an entry for")
        return FlowTarget("config", domain)
    entry_id = validate_identifier_not_empty(
        entry_id,
        "entry_id",
        suggestions=["Use ha_get_integration() to find valid config entry IDs"],
    )
    if reconfigure:
        return await reconfigure_target(client, entry_id)
    return await _entry_target(client, entry_id, flow_id)


def _finished(target: FlowTarget, outcome: FlowOutcome) -> dict[str, Any]:
    step = outcome.step
    if target.kind == "config":
        return {
            "success": True,
            "entry_id": outcome.entry_id,
            "title": step.get("title"),
            "domain": target.domain,
            "message": f"{target.domain} integration created",
            "step": step,
        }
    if target.kind == "options":
        return {
            "success": True,
            "entry_id": target.entry_id,
            "title": target.title,
            "domain": target.domain,
            "message": f"Options of {target.domain} entry {target.entry_id} saved",
            "step": step,
        }
    ended: dict[str, Any] = {
        "success": True,
        "entry_id": target.entry_id,
        "step": step,
        "message": f"The {target.kind} flow of {target.entry_id} ended",
    }
    # Read by the component in process only.
    if outcome.entry_state is not None:
        ended["entry_state"] = outcome.entry_state
        ended["entry_updated"] = outcome.entry_updated
    if outcome.entry_reason:
        ended["entry_reason"] = outcome.entry_reason
    return ended


async def run_flow_mode(
    client: Any,
    target: FlowTarget,
    *,
    flow_id: str | None,
    config: Answers,
    menu_choice: str | None,
    abort: bool,
) -> dict[str, Any]:
    """One ``ha_set_integration`` call on ``target``'s flow."""
    if abort:
        flow_id = validate_identifier_not_empty(
            flow_id,
            "flow_id",
            message="abort=True needs the flow_id of the flow to end",
        )
        return await abort_flow(client, target, flow_id)
    outcome = await advance_flow(
        client, target, flow_id=flow_id, config=config, menu_choice=menu_choice
    )
    if outcome.is_open:
        # step_response carries the outcome's warnings.
        response = await step_response(client, target, outcome)
        warnings: list[str] = []
    else:
        response = _finished(target, outcome)
        warnings = list(outcome.warnings)
    if outcome.unsent:
        warnings.append(unsent_answers_warning(outcome.unsent))
    if warnings:
        response.setdefault("warnings", []).extend(warnings)
    if outcome.new_flows:
        response["new_flows"] = outcome.new_flows
        response["message"] = response.get("message", "") + _CONTINUE_NEW_FLOWS
    if target.entry_id is not None:
        response.setdefault("entry_id", target.entry_id)
    response.setdefault("domain", target.domain)
    return response
