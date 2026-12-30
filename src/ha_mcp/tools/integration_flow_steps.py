"""One Home Assistant flow step per tool call.

Adding an integration or a helper, changing an entry's options, reconfiguring
an entry or a subentry, re-authenticating and fixing a Repairs issue each run
a Home Assistant flow. A call answers the step Home Assistant shows and
returns the next one with the ``flow_id`` that continues it, as the HA UI
does. A caller that already knows the forms may hand over their answers in
order; each goes to the step the flow is then at, unchanged, and the call
stops at the first one Core refuses.

The step comes from Core's own flow tools through the component's
``ha_mcp_tools/flow_step`` command, which also returns Core's record of the
flow, so a ``flow_id`` continues only the flow of the call's target. Without
the component (an app or standalone server on a Home Assistant without it)
``flow_steps_rest`` drives Core's REST flow endpoints instead.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, NoReturn

from .._vendor.fastmcp.exceptions import ToolError
from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode
from .component_advice import raise_component_unusable
from .component_api import (
    component_supports,
    get_component_caps,
)
from .component_flow import flow_outline, steps_after
from .config_entry_flow import (
    _reject_redaction_sentinels,
    refuse_component_entry,
    require_entry_domain,
)
from .config_entry_flow_errors import (
    auth_caused,
    raise_flow_abort,
    raise_flow_refusal,
    raise_no_answer,
    raise_not_opened,
    raise_rejected_answer,
    redacted_step,
)
from .config_entry_flow_form import _rejected_on_submit, form_submission
from .config_entry_flow_introspect import shielded_abort
from .core_refusals import raise_core_refusal
from .flow_steps_rest import RestFlowRoute
from .flow_target import (
    FlowKind,
    FlowOutcome,
    FlowRoute,
    FlowTarget,
    ends_in_error,
    record_matches,
)
from .helpers import tool_error_from_response
from .ignored_entries import refuse_ignored_entry
from .integration_schema import declared_form

__all__ = [
    "FlowKind",
    "FlowOutcome",
    "FlowTarget",
    "abort_flow",
    "advance_flow",
    "options_target",
    "preview_flow",
    "reconfigure_target",
    "step_response",
    "subentry_target",
    "unsent_answers_warning",
]

_COMMAND = "flow_step"
_COMMAND_TYPE = f"ha_mcp_tools/{_COMMAND}"
_RELOAD_PENDING = (
    "Home Assistant was still reloading the entry when the flow ended: "
    "entry_state is its state before that reload finished."
)


class _ComponentRoute:
    """A flow driven through ``ha_mcp_tools/flow_step``: one command per
    start, inspection, answer or abort."""

    def __init__(self, client: Any, target: FlowTarget) -> None:
        self._client = client
        self._target = target
        self.warnings: list[str] = []
        self.hidden_answers: list[str] = []

    @property
    def _kind(self) -> str:
        # A reauth flow is a config flow Core opened; the command knows it so.
        return "config" if self._target.kind == "reauth" else self._target.kind

    def _other_domain(self, action: str) -> list[str]:
        """The hint for a refused start on an entry of another integration than
        the one the caller named: Core refuses it at the first call for it."""
        target = self._target
        if action != "start" or not target.entry_domain:
            return []
        hint = (
            f"HA-MCP hint: {target.entry_id} is a {target.entry_domain} entry. "
            f"List the {target.domain} entries with "
            f"ha_get_integration(domain='{target.domain}')."
        )
        return [hint]

    async def _call(self, action: str, **params: Any) -> dict[str, Any]:
        """One ``flow_step`` command. Sent directly rather than through
        ``ask_component``, which answers ``None`` for a command it could not
        send: a write must keep why (a refused token stays an auth error)."""
        flow_id = params.get("flow_id")
        self.hidden_answers = []
        try:
            result: dict[str, Any] = await self._client.run_ws_command(
                {
                    "type": _COMMAND_TYPE,
                    "action": action,
                    "kind": self._kind,
                    **{
                        key: value for key, value in params.items() if value is not None
                    },
                }
            )
        except HomeAssistantCommandError as refusal:
            raise_core_refusal(
                f"{_COMMAND_TYPE} failed",
                refusal,
                {"flow_id": flow_id},
                [_FAILED_IN_HOME_ASSISTANT],
                code=ErrorCode.SERVICE_CALL_FAILED,
            )
        self.hidden_answers = list(result.get("hidden_answers") or [])
        if not result.get("ok"):
            error = result.get("error")
            error = error if isinstance(error, dict) else {}
            # A tool that raised: the exception's class is "error", its text
            # "error_text".
            message = error.get("error_text") or error.get("error") or str(error)
            # The command names the flow only while Core still holds it.
            open_id = flow_id if result.get("flow") else None
            raise_flow_refusal(
                str(message), error, open_id, suggestions=self._other_domain(action)
            )
        return result

    async def _write(self, action: str, **params: Any) -> FlowOutcome:
        """A start or an answer: a lost reply may have been applied."""
        submitted = params.get("user_input") or {}
        try:
            reply = await self._call(action, **params)
        except NO_ANSWER_ERRORS as lost:
            if isinstance(lost, HomeAssistantCommandNotSent) or auth_caused(lost):
                raise
            raise_no_answer(lost, flow_id=params.get("flow_id"), submitted=submitted)
        return _outcome(reply)

    async def start(self) -> FlowOutcome:
        target = self._target
        if target.kind == "repair":
            return await self._write(
                "start", domain=target.domain, issue_id=target.issue_id
            )
        return await self._write(
            "start",
            domain=target.domain,
            entry_id=None if target.kind == "config" else target.entry_id,
            subentry_type=target.subentry_type,
            subentry_id=target.subentry_id,
        )

    async def inspect(self, flow_id: str) -> FlowOutcome:
        await self.check(flow_id)
        domain = self._target.domain
        return _outcome(await self._call("continue", domain=domain, flow_id=flow_id))

    async def answer(
        self,
        flow_id: str,
        *,
        user_input: dict[str, Any] | None = None,
        next_step_id: str | None = None,
    ) -> FlowOutcome:
        return await self._write(
            "continue",
            domain=self._target.domain,
            flow_id=flow_id,
            user_input=user_input,
            next_step_id=next_step_id,
        )

    async def check(self, flow_id: str) -> None:
        """Core's record of the flow against the target, read without sending
        anything to the flow: a no-input answer makes Core move a flow on
        from a progress step whose task has finished. A flow Core does not
        hold is left to Core's own refusal on the call that follows."""
        record = (await self._call("record", flow_id=flow_id)).get("flow")
        if record and not record_matches(self._target, record):
            raise_not_opened(self._target, flow_id, unreadable=False)

    async def abort(self, flow_id: str) -> None:
        await self._call("abort", domain=self._target.domain, flow_id=flow_id)


def _outcome(reply: dict[str, Any]) -> FlowOutcome:
    step = reply.get("step")
    step = step if isinstance(step, dict) else {}
    flow_id = step.get("flow_id")
    entry = reply.get("entry")
    entry = entry if isinstance(entry, dict) else {}
    warnings = [_RELOAD_PENDING] if entry.get("reload_pending") else []
    return FlowOutcome(
        # Core's flow managers hold a flow until it ends.
        flow_id=flow_id if "flow" in reply and isinstance(flow_id, str) else None,
        step=step,
        aborted=reply["aborted"],
        entry_id=reply.get("entry_id"),
        subentry_id=reply.get("subentry_id"),
        entry_state=entry.get("state"),
        entry_reason=entry.get("reason"),
        entry_updated=entry.get("updated"),
        new_flows=list(reply.get("new_flows") or []),
        warnings=warnings,
    )


async def _route(client: Any, target: FlowTarget) -> FlowRoute:
    """The component's route; Core's REST endpoints only when no component
    answers at all (or, under ``legacy_component_fallback``, when it answers
    without the command)."""
    caps = await get_component_caps(client, strict=True)
    if not component_supports(caps):
        return RestFlowRoute(client, target)
    return _ComponentRoute(client, target)


def _form_fields(step: dict[str, Any]) -> Any:
    """The form's fields: Core's formatted ``fields``, or the REST step's
    raw ``data_schema``."""
    return (
        step["fields"]
        if isinstance(step.get("fields"), list)
        else step.get("data_schema")
    )


def _submission(
    target: FlowTarget,
    step: dict[str, Any],
    values: dict[str, Any],
    defaults: dict[str, Any] | None,
) -> dict[str, Any]:
    """The answer to one form: ``values`` over the values a form that edits
    something shows, as the HA dialog posts it (an options flow resets what a
    post leaves out, #2254). ``defaults`` fills only fields the form declares and
    ``values`` leaves out."""
    fields = _form_fields(step)
    if defaults and isinstance(fields, list):
        declared = {f.get("name") for f in fields if isinstance(f, dict)}
        values = {**{k: v for k, v in defaults.items() if k in declared}, **values}
    return form_submission(fields, values, keep_shown=target.edits_existing)


def _named_fields(fields: Any) -> Iterator[tuple[str, dict[str, Any]]]:
    """Each form field with its name, a section's own as ``section.field``."""
    for field in fields or []:
        yield field["name"], field
        if isinstance(inner := field.get("schema"), list):
            yield from ((f"{field['name']}.{f['name']}", f) for f in inner)


def _hidden_warnings(
    step: dict[str, Any], values: dict[str, Any], hidden: list[str]
) -> list[str]:
    """Names the caller's own ``values`` for ``step`` that Core left out
    (``hidden``), with the condition Core shows each field under."""
    given = {
        *values,
        *(
            f"{name}.{inner}"
            for name, value in values.items()
            if isinstance(value, dict)
            for inner in value
        ),
    }
    ignored = [name for name in hidden if name in given]
    if not ignored:
        return []
    shown_when = {
        name: field["visible"]
        for name, field in _named_fields(_form_fields(step))
        if name in ignored and "visible" in field
    }
    return [
        (
            f"Home Assistant left out {', '.join(ignored)}, hidden on the form for "
            f"the other answers. Shown when: {json.dumps(shown_when)}"
        )
    ]


def _judged(target: FlowTarget, outcome: FlowOutcome) -> FlowOutcome:
    if ends_in_error(target, outcome):
        raise_flow_abort(outcome.step)
    return outcome


async def _opened(
    route: FlowRoute, target: FlowTarget, flow_id: str | None
) -> FlowOutcome:
    """The step the flow is at: a new flow's first, or the open flow's."""
    if flow_id is None:
        return _judged(target, await route.start())
    return _judged(target, await route.inspect(flow_id))


# A failed command is not Core's refusal: something raised while it ran.
_FAILED_IN_HOME_ASSISTANT = (
    "Home Assistant raised an error while running the flow command; its log "
    "has the error (ha_get_logs(source='system')). A flow named by flow_id may "
    "still be open: read its step again with the same target and flow_id, or "
    "add abort=True to end it."
)


def _raise_with_progress(
    refused: ToolError, *, applied: int, step: dict[str, Any], warnings: list[str]
) -> NoReturn:
    """Re-raise a refusal, with ``warnings`` about the answers so far, the
    refused one included. Met after earlier answers of the same call went
    through, it says how many did and which step the refused one was sent to:
    a caller resending the whole list would answer that step with its first
    answer."""
    try:
        body = json.loads(str(refused))
    except ValueError:
        body = None
    if not (applied or warnings) or not isinstance(body, dict) or "error" not in body:
        raise refused
    if applied:
        progress = (
            f"The first {applied} of this call's answers were applied; the refused "
            f"one was sent to step {step.get('step_id')!r}."
        )
        if body.get("flow_id"):  # Core still holds the flow.
            progress += " With flow_id, send only the answers from that one on."
        error = body["error"]
        error["suggestions"] = [
            progress,
            *(error.get("suggestions") or [error.get("suggestion")]),
        ]
        error["suggestion"] = progress
        body["answers_applied"] = applied
    if warnings:
        body["warnings"] = [*warnings, *(body.get("warnings") or [])]
    raise tool_error_from_response(body) from refused


async def advance_flow(
    client: Any,
    target: FlowTarget,
    *,
    flow_id: str | None = None,
    config: dict[str, Any] | list[dict[str, Any]] | None = None,
    menu_choice: str | None = None,
    defaults: dict[str, Any] | None = None,
) -> FlowOutcome:
    """Start the target's flow (no ``flow_id``) or continue it, then answer
    its steps: ``menu_choice`` the menu it is at, ``config`` (a dict, or a
    list answered in order) its forms. With neither, the step it is at is
    returned. Answers left when the flow ends are counted in ``unsent``."""
    answers = [config] if isinstance(config, dict) else list(config or [])
    for given in answers:
        _reject_redaction_sentinels(given)
    route = await _route(client, target)
    if flow_id and menu_choice is not None and answers:
        if isinstance(route, RestFlowRoute):
            # Without the component an open flow takes one step per call; an
            # outdated one (legacy_component_fallback) is told to update.
            raise_component_unusable(
                await get_component_caps(client, strict=True),
                "an open flow's menu choice and its form are answered in two "
                "calls, one step each",
            )
    outcome = await _opened(route, target, flow_id)
    pending: list[tuple[str | None, dict[str, Any]]] = [
        (None, given) for given in answers
    ]
    if menu_choice is not None:
        pending.insert(0, (menu_choice, {}))
    # Each reply names only the flows its own command opened.
    opened = list(outcome.new_flows)
    left_out: list[str] = []
    for index, (choice, values) in enumerate(pending):
        open_id, current = outcome.flow_id, outcome.step
        if open_id is None:
            # Counts config answers, not a pending menu choice (as below).
            outcome.unsent = sum(1 for kept, _ in pending[index:] if kept is None)
            break
        try:
            if choice is not None:
                outcome = await route.answer(open_id, next_step_id=choice)
            else:
                answer = _submission(target, current, values, defaults)
                try:
                    outcome = await route.answer(open_id, user_input=answer)
                finally:
                    # Also when Core refuses the answer: this can be why.
                    left_out += _hidden_warnings(current, values, route.hidden_answers)
                if _rejected_on_submit(outcome.step, current):
                    raise_rejected_answer(open_id, outcome.step)
            opened += [
                new
                for new in outcome.new_flows
                if all(new.get("flow_id") != seen.get("flow_id") for seen in opened)
            ]
            _judged(target, outcome)
        except ToolError as refused:
            applied = sum(1 for kept, _ in pending[:index] if kept is None)
            _raise_with_progress(
                refused, applied=applied, step=current, warnings=left_out
            )
    outcome.new_flows = opened
    outcome.warnings = [*route.warnings, *left_out, *outcome.warnings]
    outcome.step = redacted_step(outcome.step)
    return outcome


async def abort_flow(client: Any, target: FlowTarget, flow_id: str) -> dict[str, Any]:
    """End the target's open flow ``flow_id``."""
    route = await _route(client, target)
    await route.check(flow_id)
    await route.abort(flow_id)
    return {
        "success": True,
        "flow_id": flow_id,
        "aborted": True,
        "message": "The flow was aborted; nothing it asked for was saved.",
    }


async def preview_flow(
    client: Any, target: FlowTarget, *, menu_choice: str | None = None
) -> FlowOutcome:
    """The target's first step (after ``menu_choice``, given one), read by
    starting its flow and aborting it again. Whatever step Core returns comes
    back; only Core's refusal of the call raises."""
    route = await _route(client, target)
    outcome = await route.start()
    flow_id = outcome.flow_id
    try:
        if menu_choice is not None and flow_id is not None:
            outcome = await route.answer(flow_id, next_step_id=menu_choice)
    finally:
        if outcome.flow_id is not None:
            await shielded_abort(
                route.abort, outcome.flow_id, failure="abort of a previewed flow"
            )
    return FlowOutcome(
        flow_id=None,
        step=redacted_step(outcome.step),
        aborted=outcome.aborted,
        warnings=[*route.warnings, *outcome.warnings],
    )


_LATER_FORMS_NOTE = (
    "later_forms are the steps Home Assistant's flow declares after this one. "
    "A config list answers this form and later ones in one call, one object "
    "per form. A form marked fields_depend_on_answers is built from the "
    "earlier answers and is returned by the call that answers the form "
    "before it; one marked may_follow is an unverified candidate: Home "
    "Assistant picks the next step from the answers, and the declaration does "
    "not say which of these it can pick."
)
_OPEN_STEP_MESSAGE = (
    "The flow is open at this step. Go on with flow_id and the same target "
    "arguments as this call (such as domain or entry_id): add config to answer "
    "a form or menu_choice to answer a menu; add neither to read the step again "
    "(that also moves a progress step on once its work is done); or add "
    "abort=True to end the flow."
)
_OUTLINE_LOST_WARNING = (
    "The flow's later forms could not be read: the connection to Home "
    "Assistant was lost while reading them. This form is complete; each "
    "later form is returned by the call that answers the one before it."
)


def _later_form(step: dict[str, Any], always: bool) -> dict[str, Any]:
    form = declared_form(step)
    if not always:
        form["may_follow"] = True
    return form


async def _later_forms(
    client: Any, target: FlowTarget, step: dict[str, Any]
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """The forms Core declares after ``step`` (its ``config`` or ``options``
    flow declared as a mapping of steps), and a warning when they were lost."""
    step_id = step.get("step_id")
    if target.kind not in ("config", "options") or not target.domain or not step_id:
        return None, []
    try:
        outline = await flow_outline(client, target.domain, target.kind)
    except HomeAssistantConnectionError:
        return None, [_OUTLINE_LOST_WARNING]
    declared = steps_after(outline, str(step_id)) if outline is not None else None
    if not declared:
        return None, []
    return [_later_form(later, always) for later, always in declared], []


async def step_response(
    client: Any, target: FlowTarget, outcome: FlowOutcome
) -> dict[str, Any]:
    """The response for an open step: Core's step, the later forms Core
    declares, and how to go on. A preview's (no ``flow_id``) carries only
    the step, its later forms and the warnings."""
    later, lost = await _later_forms(client, target, outcome.step)
    response: dict[str, Any] = {"step": outcome.step}
    if later:
        response["later_forms"] = later
        response["note"] = _LATER_FORMS_NOTE
    if outcome.flow_id is not None:
        response = {
            "success": True,
            "flow_id": outcome.flow_id,
            **response,
            "message": _OPEN_STEP_MESSAGE,
        }
    if warnings := list(dict.fromkeys([*outcome.warnings, *lost])):
        response["warnings"] = warnings
    return response


def unsent_answers_warning(unsent: int) -> str:
    return (
        f"The flow finished before the last {unsent} of the answers in config "
        "were sent: Home Assistant asked for fewer forms than config answers. "
        "Check the result."
    )


async def _entry(
    client: Any, entry_id: str, action: str, domain: str | None = None
) -> dict[str, Any]:
    entry: dict[str, Any] = await client.get_config_entry(entry_id)
    refuse_component_entry(entry.get("domain"), action=action, entry_id=entry_id)
    if not component_supports(await get_component_caps(client, strict=True)):
        # Core's REST endpoints start a flow for an ignored entry or one of
        # another domain; its flow tools refuse both.
        refuse_ignored_entry(entry, action=action, entry_id=entry_id)
        await require_entry_domain(client, entry, domain)
    return entry


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) else None


async def options_target(
    client: Any, entry_id: str, expected_domain: str | None = None
) -> FlowTarget:
    """The entry's options flow, refused for an entry this tool must not edit.
    With the component, ``expected_domain`` goes into the target, and Core's flow
    tool refuses an entry of another domain at the first call for it; without
    the component, such an entry is refused here."""
    entry = await _entry(client, entry_id, "change the options of", expected_domain)
    own = _text(entry.get("domain"))
    return FlowTarget(
        "options",
        expected_domain or own,
        entry_id,
        title=_text(entry.get("title")),
        entry_domain=own if expected_domain and own != expected_domain else None,
    )


async def reconfigure_target(client: Any, entry_id: str) -> FlowTarget:
    """The entry's reconfigure flow."""
    entry = await _entry(client, entry_id, "reconfigure")
    return FlowTarget("reconfigure", _text(entry.get("domain")), entry_id)


async def subentry_target(
    client: Any, entry_id: str, subentry_type: str, subentry_id: str | None = None
) -> FlowTarget:
    """The entry's subentry flow: a new ``subentry_type`` subentry, or the
    reconfigure flow of ``subentry_id``."""
    entry = await _entry(client, entry_id, "change the subentries of")
    return FlowTarget(
        "subentry",
        _text(entry.get("domain")),
        entry_id,
        subentry_type=subentry_type,
        subentry_id=subentry_id,
    )
