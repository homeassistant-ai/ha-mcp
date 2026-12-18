"""``ha_manage_hacs(action="connect_github")``: the Marketplace's GitHub sign-in.

The sign-in is the Marketplace entry's reconfigure flow, answered one step per
call: Core's confirmation form, then its progress step, whose description
carries GitHub's URL and the code the user enters there. Once GitHub confirms
the code, the next call with ``flow_id`` ends the flow, and the Marketplace's
``github_connected`` tells how, as the panel asks it.
"""

from typing import Any

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .hacs_backend import abort_flow_id, flow_data, marketplace_entry
from .helpers import raise_tool_error
from .integration_flow_steps import (
    FlowOutcome,
    FlowTarget,
    _form_fields,
    abort_flow,
    advance_flow,
    step_response,
)

_ACTION = {"action": "connect_github"}


async def _target(ws_client: Any) -> FlowTarget:
    """The Marketplace entry's reconfigure flow."""
    entry = await marketplace_entry(ws_client, _ACTION)
    return FlowTarget("reconfigure", "marketplace", entry["entry_id"])


def _entry_after(outcome: FlowOutcome) -> str:
    """The Marketplace entry's state and reason after the flow, as Core gave
    them, for a Marketplace that did not answer."""
    if outcome.entry_state is None:
        return "its entry's state after the flow was not read"
    reason = f": {outcome.entry_reason}" if outcome.entry_reason else ""
    return f"its entry is '{outcome.entry_state}'{reason}"


async def _outcome(
    ws_client: Any, flow_id: str, outcome: FlowOutcome
) -> dict[str, Any]:
    """The flow ended with Core's step, after the reload Core ran with the
    new token; the Marketplace says whether GitHub is connected."""
    answer: dict[str, Any] = {
        **_ACTION,
        "flow_id": flow_id,
        "step": outcome.step,
        "entry_state": outcome.entry_state,
        "entry_reason": outcome.entry_reason,
    }
    warnings = list(outcome.warnings)
    try:
        info = await ws_client.send_command("marketplace/info")
    except (
        HomeAssistantCommandError,
        HomeAssistantCommandTimeout,
        HomeAssistantConnectionError,
    ) as err:
        warnings.append(
            f"The Marketplace did not report its GitHub state ({err}); "
            f"{_entry_after(outcome)}. Read store.github_connected "
            "with ha_get_hacs_info(action='search')."
        )
        return {**answer, "github_connected": None, "warnings": warnings}
    if not (info.get("result") or {}).get("github_connected"):
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "The GitHub sign-in ended without connecting an account; step "
                "is how Home Assistant ended it.",
                suggestions=[
                    "Start it again with ha_manage_hacs(action='connect_github')."
                ],
                context={**answer, "github_connected": False},
            )
        )
    return {
        **answer,
        "github_connected": True,
        "message": "The sign-in flow ended, and the Marketplace reports GitHub "
        "as connected.",
        **({"warnings": warnings} if warnings else {}),
    }


async def _open_step(
    client: Any, target: FlowTarget, outcome: FlowOutcome
) -> dict[str, Any]:
    """Core's open step; this action takes no answers, so the driver's
    message about config and menu_choice is replaced."""
    answer = await step_response(client, target, outcome)
    answer["message"] = (
        "The sign-in flow is open at this step. Call connect_github again with "
        "flow_id to move on (it takes no config), or with flow_id and abort=True "
        "to end the flow."
    )
    return flow_data(_ACTION, answer)


async def connect_github(
    ws_client: Any, *, client: Any, flow_id: str | None, abort: bool | None
) -> dict[str, Any]:
    target = await _target(ws_client)
    if abort:
        return flow_data(
            _ACTION, await abort_flow(client, target, abort_flow_id(flow_id))
        )
    if flow_id is None:
        return await _open_step(client, target, await advance_flow(client, target))
    outcome = await advance_flow(client, target, flow_id=flow_id)
    if outcome.is_open and _form_fields(outcome.step) is not None:
        # The confirmation form has no fields; answering it asks GitHub for
        # the code. GitHub's progress step is not answered: it waits for the
        # user.
        outcome = await advance_flow(client, target, flow_id=flow_id, config={})
    if outcome.is_open:
        return await _open_step(client, target, outcome)
    return await _outcome(ws_client, flow_id, outcome)
