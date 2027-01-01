"""Flow steps without the ``ha_mcp_tools`` component, over Core's REST flow
endpoints.

For an app or standalone server on a Home Assistant without the component
only. Core's step is returned as its REST endpoint serves it (raw
``data_schema``, ``errors``, ``menu_options``, ``description_placeholders``),
with a warning that the texts need the component. Core's REST endpoints do not
say what a flow was opened for, so this server remembers the flows it opened;
a config flow Core lists in ``config_entries/flow/progress`` (the flows no
user started, such as a reauth flow) is bound from that row, and any other is
refused.
"""

from __future__ import annotations

import asyncio
from typing import Any, NoReturn

from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest.transport import _RETRYABLE_GATEWAY_STATUS
from ..client.rest_client import HomeAssistantAPIError
from ..errors import ErrorCode
from .component_advice import COMPONENT_INSTALL_HINT
from .config_entry_flow import (
    _created_subentry_id,
    _subentry_ids,
    subentry_create_lock,
)
from .config_entry_flow_errors import (
    _parse_flow_api_error,
    auth_caused,
    raise_flow_refusal,
    raise_no_answer,
    raise_not_opened,
)
from .config_entry_flow_introspect import _FlowType
from .config_flows_in_progress import read_flows_in_progress
from .flow_target import FlowOutcome, FlowTarget, record_matches
from .no_component import no_component_only

NO_COMPONENT_FLOW_WARNING = (
    "Home Assistant's flow step is returned as its REST API serves it: field "
    "labels, help text, menu option labels and translated errors need the "
    f"ha_mcp_tools component. {COMPONENT_INSTALL_HINT}"
)
_ENTRY_STATE_UNREAD = (
    "The flow ended; the entry's state after the reload Home Assistant runs, "
    "and whether the flow changed it, are read only through the ha_mcp_tools "
    "component."
)

# The REST resource of each flow kind's manager.
_RESOURCES = {
    "config": "/config/config_entries/flow",
    "reconfigure": "/config/config_entries/flow",
    "reauth": "/config/config_entries/flow",
    "options": "/config/config_entries/options/flow",
    "subentry": "/config/config_entries/subentries/flow",
    "repair": "/repairs/issues/fix",
}
# The kinds Core's config flow manager holds; in progress it lists only the
# flows no user started.
_CONFIG_KINDS = ("config", "reconfigure", "reauth")
# A submit left unanswered this long counts as a lost reply.
_ANSWER_TIMEOUT_S = 20.0

# flow_id -> the anchor of the target it was opened for. An ha-mcp restart
# empties it.
opened_flows: dict[str, tuple[Any, ...]] = {}


def reset_opened_flows() -> None:
    """Forget every flow this server opened, as an ha-mcp restart does."""
    opened_flows.clear()


def _anchor(target: FlowTarget) -> tuple[Any, ...]:
    owner = target.domain if target.kind in ("config", "repair") else target.entry_id
    return (
        target.kind,
        owner,
        target.subentry_type,
        target.subentry_id,
        target.issue_id,
    )


async def progress_record(client: Any, flow_id: str) -> dict[str, Any] | None:
    """Core's row for a config flow it lists in progress, in the component's
    record shape; ``None`` when Core does not list it or the read failed."""
    flows = await read_flows_in_progress(client)
    flow = next((f for f in flows or [] if f.get("flow_id") == flow_id), None)
    if flow is None:
        return None
    context = flow.get("context")
    context = context if isinstance(context, dict) else {}
    source = context.get("source")
    return {
        "kind": source if source in _CONFIG_KINDS else "config",
        "handler": flow.get("handler"),
        "entry_id": context.get("entry_id"),
    }


def _raise_refusal(err: HomeAssistantAPIError, flow_id: str | None) -> NoReturn:
    parsed = _parse_flow_api_error(err)
    # Core's flow views answer 404 only for a flow it no longer holds.
    gone = err.status_code == 404
    if gone and flow_id is not None:
        opened_flows.pop(flow_id, None)
    raise_flow_refusal(
        parsed["message"],
        {"status_code": err.status_code, "response_body": parsed["raw"]},
        None if gone else flow_id,
        code=ErrorCode.RESOURCE_NOT_FOUND
        if err.status_code == 404
        else ErrorCode.VALIDATION_INVALID_PARAMETER
        if parsed["field_errors"]
        else ErrorCode.SERVICE_CALL_FAILED,
    )


def _outcome(step: Any) -> FlowOutcome:
    step = step if isinstance(step, dict) else {}
    flow_id = step.get("flow_id")
    result = step.get("result")
    created = result.get("entry_id") if isinstance(result, dict) else None
    aborted = step.get("type") == _FlowType.ABORT
    ended = aborted or step.get("type") == _FlowType.CREATE_ENTRY
    return FlowOutcome(
        flow_id=None if ended or not isinstance(flow_id, str) else flow_id,
        step=step,
        aborted=aborted,
        entry_id=created if step.get("type") == "create_entry" else None,
    )


class RestFlowRoute:
    """A flow driven through Core's REST flow endpoints."""

    def __init__(self, client: Any, target: FlowTarget) -> None:
        self._client = client
        self._target = target
        self.warnings = [NO_COMPONENT_FLOW_WARNING]
        self.hidden_answers: list[str] = []  # Only the component names them.

    def _url(self, flow_id: str) -> str:
        return f"{_RESOURCES[self._target.kind]}/{flow_id}"

    async def _write(
        self, send: Any, *, flow_id: str | None, submitted: dict[str, Any]
    ) -> FlowOutcome:
        """A start or an answer. Core's refusal raises with its text; a lost
        reply may have been applied."""
        try:
            step = await asyncio.wait_for(send(), timeout=_ANSWER_TIMEOUT_S)
        except HomeAssistantAPIError as err:
            if (err.status_code or 0) in _RETRYABLE_GATEWAY_STATUS:
                raise_no_answer(err, flow_id=flow_id, submitted=submitted)
            if err.status_code in (400, 404, 422):
                _raise_refusal(err, flow_id)
            raise
        except (TimeoutError, *NO_ANSWER_ERRORS) as lost:
            if auth_caused(lost):
                raise
            raise_no_answer(lost, flow_id=flow_id, submitted=submitted)
        outcome = _outcome(step)
        if outcome.flow_id is None and flow_id is not None:
            opened_flows.pop(flow_id, None)
            if self._target.entry_id and _ENTRY_STATE_UNREAD not in self.warnings:
                self.warnings.append(_ENTRY_STATE_UNREAD)
        return outcome

    async def _start(self) -> Any:
        target, client = self._target, self._client
        if target.kind == "config":
            return await client.start_config_flow(target.domain)
        if target.kind == "options":
            return await client.start_options_flow(target.entry_id)
        if target.kind == "reconfigure":
            return await client.start_reconfigure_flow(target.domain, target.entry_id)
        if target.kind == "subentry":
            return await client.start_config_subentry_flow(
                target.entry_id, target.subentry_type, subentry_id=target.subentry_id
            )
        return await client._request(
            "POST",
            _RESOURCES["repair"],
            json={"handler": target.domain, "issue_id": target.issue_id},
        )

    @no_component_only
    async def start(self) -> FlowOutcome:
        outcome = await self._write(self._start, flow_id=None, submitted={})
        if outcome.flow_id is not None:
            opened_flows[outcome.flow_id] = _anchor(self._target)
        return outcome

    @no_component_only
    async def check(self, flow_id: str) -> None:
        if opened_flows.get(flow_id) == _anchor(self._target):
            return
        record = None
        if flow_id not in opened_flows and self._target.kind in _CONFIG_KINDS:
            record = await progress_record(self._client, flow_id)
            if record_matches(self._target, record):
                opened_flows[flow_id] = _anchor(self._target)
                return
        raise_not_opened(
            self._target,
            flow_id,
            unreadable=record is None and flow_id not in opened_flows,
        )

    @no_component_only
    async def inspect(self, flow_id: str) -> FlowOutcome:
        """Core answers a GET by running the step again without input, so
        it is classified like an answer."""
        await self.check(flow_id)
        return await self._write(
            lambda: self._client._request("GET", self._url(flow_id)),
            flow_id=flow_id,
            submitted={},
        )

    @no_component_only
    async def answer(
        self,
        flow_id: str,
        *,
        user_input: dict[str, Any] | None = None,
        next_step_id: str | None = None,
    ) -> FlowOutcome:
        payload = (
            {"next_step_id": next_step_id}
            if next_step_id is not None
            else dict(user_input or {})
        )

        async def send() -> Any:
            return await self._client._request("POST", self._url(flow_id), json=payload)

        target = self._target
        if target.kind != "subentry" or target.subentry_id is not None:
            return await self._write(send, flow_id=flow_id, submitted=payload)
        # Core's REST answer does not name the subentry a create added.
        entry_id = str(target.entry_id)
        async with subentry_create_lock(entry_id):
            before = await _subentry_ids(self._client, entry_id) or set()
            outcome = await self._write(send, flow_id=flow_id, submitted=payload)
            if outcome.step.get("type") == "create_entry":
                outcome.subentry_id = await _created_subentry_id(
                    self._client, entry_id, before
                )
        return outcome

    @no_component_only
    async def abort(self, flow_id: str) -> None:
        try:
            await self._client._request("DELETE", self._url(flow_id))
        except HomeAssistantAPIError as err:
            if err.status_code in (400, 404):
                _raise_refusal(err, flow_id)
            raise
        opened_flows.pop(flow_id, None)
