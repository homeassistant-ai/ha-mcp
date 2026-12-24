"""Repairs issues for ``ha_manage_updates``: ignore, un-ignore and fix."""

from typing import Any

from ..client.exceptions import (
    NO_ANSWER_ERRORS,
    HomeAssistantCommandError,
)
from ..errors import ErrorCode, create_error_response
from .config_entry_flow import COMPONENT_DOMAIN, is_component_domain
from .core_refusals import failure_text, refusal_code
from .helpers import core_error_message, raise_tool_error, validate_identifier_not_empty
from .integration_flow_steps import (
    FlowOutcome,
    FlowTarget,
    abort_flow,
    advance_flow,
    step_response,
    unsent_answers_warning,
)

# Core's code for an issue its registry does not hold.
_UNKNOWN_ISSUE = "unknown_issue"


def _repair_items(
    action: str, repairs: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """``repairs`` as given, refused unless every item names a domain and an
    issue_id, and unless it holds exactly one for ``fix_repair``."""
    items = repairs or []
    if (
        not items
        or (action == "fix_repair" and len(items) != 1)
        or not all(
            isinstance(r, dict)
            and isinstance(r.get("domain"), str)
            and isinstance(r.get("issue_id"), str)
            for r in items
        )
    ):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"'{action}' requires repairs: a list of "
                "{'domain': ..., 'issue_id': ...} objects"
                + (", exactly one." if action == "fix_repair" else "."),
                suggestions=[
                    (
                        "Read domain and issue_id from ha_get_overview's repairs "
                        "(include_dismissed_repairs=True lists ignored ones too)"
                    ),
                ],
                context={"action": action},
            )
        )
    return items


async def set_repairs_ignored(
    client: Any, action: str, repairs: list[dict[str, Any]] | None
) -> dict[str, Any]:
    """Ignore or un-ignore Repairs issues, collecting per-item results; Home
    Assistant decides whether it holds each issue. A transport failure
    propagates and ends the batch."""
    items = _repair_items(action, repairs)
    ignore = action == "ignore_repair"
    results: list[dict[str, Any]] = []
    for item in items:
        context = {"domain": item["domain"], "issue_id": item["issue_id"]}
        try:
            await client.run_ws_command(
                {"type": "repairs/ignore_issue", **context, "ignore": ignore},
                expected_error_codes=frozenset({_UNKNOWN_ISSUE}),
            )
        except HomeAssistantCommandError as refusal:
            unknown = refusal.code == _UNKNOWN_ISSUE
            results.append(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND if unknown else refusal_code(refusal),
                    core_error_message(refusal),
                    context={**context, "ha_error_code": refusal.code},
                    suggestions=["Use ha_get_overview() to list Repairs issues"]
                    if unknown
                    else None,
                )
            )
        else:
            results.append({"success": True, **context, "ignored": ignore})
    succeeded = sum(1 for r in results if r["success"])
    failed = len(items) - succeeded
    return {
        "success": failed == 0,
        "action": action,
        "requested": len(items),
        "succeeded": succeeded,
        "failed": failed,
        "results": results,
    }


def _refuse_component_issue(domain: str, issue_id: str) -> None:
    """HA-MCP policy: the component's own fixes restart Home Assistant or
    replace the token this server runs on."""
    if not is_component_domain(domain):
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Cannot run the fix flow of ha-mcp's own '{COMPONENT_DOMAIN}' "
            "issues with this tool: their fixes restart Home Assistant or "
            "replace the token this server runs on.",
            suggestions=["Fix it in Home Assistant under Settings > System > Repairs."],
            context={"domain": domain, "issue_id": issue_id},
        )
    )


# How a caller goes on with the flow Core hands a fix over to.
_CONTINUE_NEXT_FLOW = (
    "Home Assistant handed the fix over to another flow: next_flow ([flow "
    "type, flow_id]), or new_flows (Home Assistant's record of each flow that "
    "appeared during the call; same_target marks one of this integration or "
    "entry, any other may be unrelated). Continue a config flow with ha_set_integration (the "
    "integration's domain, or the entry's entry_id for its reauth flow), an "
    "options flow with ha_set_integration and that entry_id, a subentry flow "
    "with ha_config_set_helper(helper_type='config_subentry'), or continue it "
    "in Home Assistant's UI."
)


async def _issue_gone(
    client: Any, target: FlowTarget, warnings: list[str]
) -> bool | None:
    """Whether Core no longer holds the issue once its fix flow ended; None,
    with a warning, when Core's answer could not be read (the flow ran)."""
    try:
        await client.run_ws_command(
            {
                "type": "repairs/get_issue_data",
                "domain": target.domain,
                "issue_id": target.issue_id,
            },
            expected_error_codes=frozenset({_UNKNOWN_ISSUE}),
        )
        return False
    except NO_ANSWER_ERRORS as err:
        reason = str(err) or type(err).__name__
    except HomeAssistantCommandError as refusal:
        if refusal.code == _UNKNOWN_ISSUE:
            return True
        reason = failure_text(refusal)
    warnings.append(
        f"The fix flow ended, but whether Home Assistant still holds the issue "
        f"could not be read ({reason})"
    )
    return None


async def _finished(
    client: Any, target: FlowTarget, outcome: FlowOutcome
) -> dict[str, Any]:
    """A fix flow that ended or handed over to another flow; ``fixed`` is
    whether Core removed the issue (Core deletes it unless the flow aborted)."""
    step = outcome.step
    warnings = list(outcome.warnings)
    fixed = await _issue_gone(client, target, warnings)
    response: dict[str, Any] = {
        "success": True,
        "domain": target.domain,
        "issue_id": target.issue_id,
        "fixed": fixed,
        "step": step,
        "message": "Home Assistant fixed the issue and removed it from Repairs."
        if fixed
        else "The fix flow ended without fixing the issue."
        if fixed is False
        else "The fix flow ended.",
    }
    if next_flow := step.get("next_flow"):
        response["next_flow"] = next_flow
    if outcome.new_flows:
        response["new_flows"] = outcome.new_flows
    if next_flow or outcome.new_flows:
        response["message"] += " " + _CONTINUE_NEXT_FLOW
    if outcome.unsent:
        warnings.append(unsent_answers_warning(outcome.unsent))
    if warnings:
        response["warnings"] = warnings
    return response


async def fix_repair(
    client: Any,
    repairs: list[dict[str, Any]] | None,
    *,
    flow_id: str | None,
    config: dict[str, Any] | list[dict[str, Any]] | None,
    menu_choice: str | None,
    abort: bool,
) -> dict[str, Any]:
    """One step of the fix flow of the single issue in ``repairs``."""
    [item] = _repair_items("fix_repair", repairs)
    domain, issue_id = item["domain"], item["issue_id"]
    _refuse_component_issue(domain, issue_id)
    target = FlowTarget("repair", domain, issue_id=issue_id)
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
        return {
            "domain": domain,
            "issue_id": issue_id,
            **await step_response(client, target, outcome),
        }
    return await _finished(client, target, outcome)
