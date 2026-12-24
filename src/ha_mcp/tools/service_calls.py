"""``ha_call_service`` through the component: Core's own ``call_action`` tool.

The component hands the call to ``homeassistant__call_action``
(``websocket_api/call_service.py``), so targets, templates, validation, errors
and responses are Core's; this module builds the request and words the reply.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, NoReturn

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
)
from ..errors import (
    ErrorCode,
    create_entity_not_found_error,
    create_entity_unavailable_after_dispatch_error,
    create_error_response,
    create_validation_error,
)
from .component_api import (
    component_failed,
    component_serves,
    invalidate_caps,
    is_unknown_command,
    raise_malformed_reply,
)
from .helpers import raise_core_refusal, raise_tool_error
from .service_response import SERVICE_FAILED_AFTER_DISPATCH_HINT

WS_CALL_ACTION = "ha_mcp_tools/call_action"

type _Projection = Callable[[list[Any], str | None], tuple[list[Any], list[str]]]

# A group can hold a whole house; the refusal names the first of its members.
_MEMBERS_SHOWN = 10


@dataclass(frozen=True)
class ServiceCall:
    """One call as the tool received it, and how to confirm it."""

    domain: str
    service: str
    entity_id: str | None = None
    target: dict[str, Any] | None = None
    data: dict[str, Any] | None = None
    confirm: bool = False
    expected_state: str | None = None

    @property
    def action(self) -> str:
        return f"{self.domain}.{self.service}"

    def named(self) -> dict[str, Any]:
        """The call's own arguments, for its reply or its error."""
        return {
            "domain": self.domain,
            "service": self.service,
            "entity_id": self.entity_id,
            **({"target": self.target} if self.target else {}),
        }

    def request(self) -> dict[str, Any]:
        """The call as the component takes it."""
        request: dict[str, Any] = {"action": self.action, "confirm": self.confirm}
        if self.expected_state is not None:
            request["expected_state"] = self.expected_state
        if target := self._core_target():
            request["target"] = target
        if self.data:
            request["data"] = self.data
        return request

    def _core_target(self) -> dict[str, Any]:
        target = dict(self.target or {})
        if not self.entity_id:
            return target
        if also := target.get("entity_id"):
            listed = _listed(also) if isinstance(also, str) else also
            target["entity_id"] = [*_listed(self.entity_id), *listed]
        else:
            target["entity_id"] = self.entity_id
        return target


def _listed(entity_ids: str) -> list[str]:
    """The ids in a comma-separated string; a template keeps its commas."""
    if "{" in entity_ids:
        return [entity_ids]
    return [entity_id.strip() for entity_id in entity_ids.split(",")]


async def send_service_call(
    client: HomeAssistantClient, call: ServiceCall, *, timeout: float
) -> dict[str, Any] | None:
    """What the component saw of the call.

    ``None`` when no component answers, before anything was sent. A connection
    lost after sending raises ``HomeAssistantConnectionError``: the call may
    have run, so the caller must not send it again.
    """
    from ..visibility.enforcement import enforced_matcher, scrub_records

    if not await component_serves(client):
        return None
    matcher = await enforced_matcher(client, "ha_call_service")
    try:
        seen = await client.run_ws_command(
            {
                "type": WS_CALL_ACTION,
                **call.request(),
                "timeout": timeout,
                "hidden": sorted(matcher.hidden) if matcher else [],
            }
        )
    except HomeAssistantCommandNotSent as exc:
        component_failed(WS_CALL_ACTION, f"not sent: {exc}", exc)
        return None
    except HomeAssistantCommandError as exc:
        if is_unknown_command(exc):
            invalidate_caps(client)
            component_failed(WS_CALL_ACTION, f"refused: {exc}", exc)
            return None
        raise_core_refusal(WS_CALL_ACTION, {"error": str(exc), **exc.refusal_fields()})
    if not isinstance(seen, dict) or not {"ok", "overreach"} & seen.keys():
        raise_malformed_reply(WS_CALL_ACTION, "answered without a result")
    if matcher and "states" in seen:
        reported = {state["entity_id"] for state in seen["states"]}
        seen["states"] = scrub_records(seen["states"], matcher)
        seen["withheld"] = reported - {state["entity_id"] for state in seen["states"]}
    return seen


def service_call_reply(
    call: ServiceCall,
    seen: dict[str, Any],
    project: _Projection,
    *,
    return_response: bool = False,
) -> dict[str, Any]:
    """The reply for a call that Core accepted; raises otherwise."""
    if overreach := seen.get("overreach"):
        _raise_overreach(overreach)
    if not seen["ok"]:
        _raise_refused(call, seen, project)
    targets = seen["targets"] or []
    verified = _verified_state(call, seen)
    result, warnings = project(seen["states"], ",".join(targets) or None)
    reply: dict[str, Any] = {
        "success": True,
        **call.named(),
        "parameters": call.data,
        "result": result,
        "context_id": seen["context_id"],
    }
    if seen["expanded"]:
        reply["targets"] = targets
    if return_response or "response" in seen["answer"]:
        reply["service_response"] = seen["answer"].get("response")
    if seen["unconfirmed"]:
        reply["partial"] = True
        reply["unconfirmed"] = seen["unconfirmed"]
    elif verified is not None:
        reply["verified_state"] = verified
    reply |= _left_out(seen)
    if seen["targets"] == [] and not seen["states"]:
        warnings.append(
            f"The target holds no entity Home Assistant offers {call.action} for, "
            "so nothing may have happened."
        )
    if warnings:
        reply["warnings"] = warnings
    return reply


def _raise_overreach(overreach: dict[str, list[str]]) -> NoReturn:
    """The target spares a member of a group it also targets."""
    reached = "; ".join(
        f"{group} would also change {', '.join(members[:_MEMBERS_SHOWN])}"
        + (f" and {more} more" if (more := len(members) - _MEMBERS_SHOWN) > 0 else "")
        for group, members in overreach.items()
    )
    raise_tool_error(
        create_validation_error(
            f"Nothing was sent: {reached}. A group passes an action on to all its "
            "members. Target the entities to change by name, without the group or "
            "an area that holds it.",
            parameter="target",
        )
    )


def _verified_state(call: ServiceCall, seen: dict[str, Any]) -> str | None:
    """The state the one entity a confirmed call names is in; raises when it is
    gone or out of reach. ``None`` for any other call, and for a state withheld
    because it names a hidden entity."""
    named = [*(seen["targets"] or ()), *seen["missing"].get("entity", ())]
    if not call.confirm or seen["expanded"] or len(named) != 1:
        return None
    (entity_id,) = named
    states = {state["entity_id"]: state["state"] for state in seen["states"]}
    if entity_id in seen.get("withheld", ()):
        return None
    if entity_id not in states:
        raise_tool_error(create_entity_not_found_error(entity_id))
    if seen["unconfirmed"] and states[entity_id] == "unavailable":
        raise_tool_error(create_entity_unavailable_after_dispatch_error(entity_id))
    return str(states[entity_id])


def _left_out(seen: dict[str, Any]) -> dict[str, Any]:
    """The parts of the target Home Assistant did not act on, where there are any."""
    return {key: seen[key] for key in ("missing", "not_applicable") if seen[key]}


def _raise_refused(
    call: ServiceCall, seen: dict[str, Any], project: _Projection
) -> NoReturn:
    """Core's own refusal, or what the action raised. One entity's error ends the
    call after the others acted, so the states then read come with it."""
    answer = seen["answer"]
    code = ErrorCode.VALIDATION_FAILED
    lister = f"ha_list_services(domain='{call.domain}', detail_level='full')"
    suggestions = [f"{lister} lists its services with their targets and fields"]
    context = {**call.named(), "context_id": seen["context_id"], **_left_out(seen)}
    if seen["reached_action"]:
        context["result"], _ = project(seen["states"], ",".join(seen["targets"] or ()))
        code = ErrorCode.SERVICE_CALL_FAILED
        suggestions.insert(0, SERVICE_FAILED_AFTER_DISPATCH_HINT)
    raise_tool_error(
        create_error_response(
            code,
            str(answer.get("error_text") or answer.get("error")),
            context=context,
            suggestions=suggestions,
        )
    )
