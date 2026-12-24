"""The ``assist_control`` command: Assist's device control tools, for ``ha_call_assist``.

The tools are the intent tools of Core's Assist LLM API, called in process as
the command's user: their fields, how they match a target and what they do are
Core's. This module says which of them are offered, and leaves out of a target
what ha-mcp must not act on: hidden entities, and the automations, scripts and
scenes that have their own tools. Where Core's tool cannot leave one out, the
call is withheld. An error text here is one that Core raised; what ha-mcp
withholds is told apart from it.
"""

from __future__ import annotations

import copy
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

import probatio
import voluptuous as vol
from homeassistant.components.intent_script.helpers import ScriptIntentHandler
from homeassistant.components.todo import DOMAIN as TODO_DOMAIN
from homeassistant.const import ATTR_ENTITY_ID, EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, State, callback, valid_entity_id
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.intent import async_register as async_register_intent
from homeassistant.loader import async_get_issue_integration
from homeassistant.util.ulid import ulid_now

from ..component_command import ComponentCommand
from ..config_file_items import _DOMAINS as _CONFIG_DOMAINS
from ..core_contract import tool_row
from ..core_tool import _raised, llm_context
from .call_service import _await_states, _Call, _confirming_state, _members, _observe
from .constants import CALL_SERVICE_MAX_TIMEOUT
from .registry import _state_as_dict


class _Withheld(intent.IntentError):
    """ha-mcp does not make the call. An intent error, which Core passes on."""

    def __init__(self, **why: list[str]) -> None:
        super().__init__()
        self.why = why


@dataclass
class _ControlCall:
    """One call of an Assist tool, what it may not act on and what came of it."""

    hass: HomeAssistant
    watched: _Call
    hidden: frozenset[str]
    # When to stop waiting, on the loop's clock; None for a call not waited for.
    deadline: float | None
    # Service -> the state that confirms it; any write confirms another.
    service_states: dict[str, str]
    # Automations, scripts and scenes the target holds, and groups holding one.
    left_out: list[str] = field(default_factory=list)
    # Entity -> why the action on it failed, which Core only logs.
    failed: dict[str, str] = field(default_factory=dict)
    # What a tool acts on whose result lists no entity.
    named: list[str] = field(default_factory=list)
    # What the call acts on, confirmed or not.
    awaited: frozenset[str] = frozenset()

    def keep(self, states: list[State], name: str | None) -> list[State]:
        """Those of ``states``, matched by ``name`` if any, to act on."""
        return [state for state in states if self._keeps(state.entity_id, name)]

    def _keeps(self, entity_id: str, name: str | None) -> bool:
        # The policy gate judged such a name as that entity's ID
        # (policy/assist_calls.py), so it stands for no other entity.
        if name and valid_entity_id(name) and entity_id != name:
            return False
        members = _members(self.hass, entity_id)
        # A named group acts on all its members, as with ha_call_service.
        if ({entity_id} if name else {entity_id} | members) & self.hidden:
            return False
        if any(
            eid.partition(".")[0] in _CONFIG_DOMAINS for eid in (entity_id, *members)
        ):
            self.left_out.append(entity_id)
            return False
        return True

    def await_states(self, states: list[State]) -> None:
        """Wait for ``states`` to be written, from now on."""
        if self.deadline is not None:
            self.awaited = frozenset(state.entity_id for state in states)
            self.watched.pending = dict.fromkeys(self.awaited)

    def time_left(self) -> float:
        if self.deadline is None:
            return 0
        return max(0, self.deadline - self.hass.loop.time())

    @callback
    def heard_service(self, event: Event[Any]) -> None:
        """Await the service Core calls now: the end state of one that sets
        nothing else, any write for another. The last one counts, as setting a
        humidifier first turns it on."""
        data = event.data["service_data"]
        if event.context.id != self.watched.context.id:
            return
        bare = data.keys() == {ATTR_ENTITY_ID}
        expected = self.service_states.get(event.data["service"]) if bare else None
        for entity_id in self.awaited & {*_listed(data.get(ATTR_ENTITY_ID, []))}:
            self.watched.settled.clear()
            self.watched.pending[entity_id] = _confirming_state(
                self.hass, entity_id, expected
            )


def _listed(entity_ids: str | list[str]) -> list[str]:
    return [entity_ids] if isinstance(entity_ids, str) else entity_ids


def _handler(hass: HomeAssistant, tool: llm.IntentTool) -> intent.IntentHandler:
    """What Core runs for ``tool``, looked up by its intent."""
    return next(h for h in intent.async_get(hass) if h.intent_type == tool.intent_type)


def _offered(hass: HomeAssistant, tools: list[llm.Tool]) -> list[llm.IntentTool]:
    """Core's intent tools that act on an entity of this home, by its name.

    Core's metadata tells them apart: a script is no intent tool, an intent
    script is marked as reaching outside, and a tool without a ``name`` targets
    no entity, as cancelling all timers. An intent script that replaces one of
    Core's intents keeps the metadata, so the handler is checked too. To-do
    lists, which nothing tells from devices, have their own ha-mcp tools.
    """
    return [
        tool
        for tool in tools
        if isinstance(tool, llm.IntentTool)
        and not (tool.annotations.read_only or tool.annotations.open_world)
        and tool.integration not in (None, TODO_DOMAIN)
        and (integration := async_get_issue_integration(hass, tool.integration))
        and integration.is_built_in
        and not isinstance(_handler(hass, tool), ScriptIntentHandler)
        and "name" in _fields(tool)
    ]


def _fields(tool: llm.Tool) -> dict[str, Any]:
    """The fields ``tool`` takes, as Core describes them."""
    fields: dict[str, Any] = tool_row(tool, llm.selector_serializer)["schema"][
        "properties"
    ]
    return fields


async def _assist_control(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Describe the offered tools, or run one with ``args``.

    A run answers with Core's result whole, beside the states of what it acted
    on, or with what it ``raised``. Core refuses a tool that is not ``offered``
    as one it does not have.
    """
    context = msg["ha_mcp_context"]
    api = await llm.async_get_api(hass, llm.LLM_API_ASSIST, llm_context(hass, context))
    offered = _offered(hass, api.tools)
    api.tools = [*offered]
    if "args" not in msg:
        return {
            "described": [tool_row(tool, api.custom_serializer) for tool in offered]
        }
    tool = next((tool for tool in offered if tool.name == msg["tool"]), None)
    if tool is None:
        return {
            "raised": await _not_found(api, msg["tool"]),
            "offered": sorted(tool.name for tool in offered),
        }
    call = _ControlCall(
        hass,
        _Call(args=msg["args"], context=context),
        hidden=frozenset(msg["hidden"]),
        deadline=hass.loop.time() + msg["timeout"] if msg["confirm"] else None,
        service_states=msg["service_states"],
    )
    stop_observing = _observe(hass, call.watched)
    stop_hearing = hass.bus.async_listen(EVENT_CALL_SERVICE, call.heard_service)
    try:
        answer = await _run(api, tool, call)
        await _await_states(hass, call.watched, call.time_left())
    except probatio.Invalid as err:
        # Core's error text holds only the first problem.
        problems = [str(problem) for problem in getattr(err, "errors", None) or [err]]
        return {
            "raised": _raised(err),
            "problems": problems,
            "fields": sorted(_fields(tool)),
        }
    except _Withheld as withheld:
        return {"withheld": {"left_out": call.left_out, **withheld.why}}
    except HomeAssistantError as err:
        return {
            "raised": _failure(err),
            "refused": _sent_nothing(err, call),
            "left_out": call.left_out,
            "failed": call.failed,
        }
    finally:
        stop_hearing()
        stop_observing()
    return {
        "result": answer,
        "context_id": context.id,
        "states": [
            _state_as_dict(state)
            for entity_id in _acted_on(answer, call)
            if (state := hass.states.get(entity_id)) is not None
        ],
        "unconfirmed": sorted(call.watched.pending),
        "left_out": call.left_out,
        "failed": call.failed,
    }


async def _not_found(api: llm.APIInstance, name: str) -> dict[str, Any]:
    """Core's own refusal of a tool that ``api`` does not hold."""
    try:
        await _call_tool(api, name, {})
    except HomeAssistantError as err:
        return _raised(err)
    raise AssertionError(f"{name} is offered")


def _acted_on(answer: dict[str, Any], call: _ControlCall) -> list[str]:
    """The entities Core says it acted on, which it lists beside areas and
    floors. A humidifier tool lists none."""
    listed = [
        row["id"]
        for row in answer["data"].get("success", [])
        if row["type"] == intent.IntentResponseTargetType.ENTITY
    ]
    return listed or call.named


def _failure(err: HomeAssistantError) -> dict[str, Any]:
    """What a call raised. Core names only the intent when something under it
    failed, and keeps the reason as the cause."""
    raised = _raised(err)
    if (cause := err.__cause__) is not None:
        raised["cause"] = str(cause) or type(cause).__name__
    if isinstance(err, intent.MatchFailedError) and err.result.no_match_reason:
        raised["no_match_reason"] = err.result.no_match_reason.name
        raised["entities"] = [state.entity_id for state in err.result.states]
    return raised


def _sent_nothing(err: HomeAssistantError, call: _ControlCall) -> bool:
    """Whether Core refused the call before it acted. Not every handler passes
    the context on or calls a service, so without a service call seen, an error
    from below counts as one that may have acted, except the one that Core
    raises for input it rejects."""
    return not call.watched.reached_action and (
        err.__cause__ is None or isinstance(err.__cause__, ServiceValidationError)
    )


def _check_fields(tool: llm.IntentTool, args: dict[str, Any]) -> None:
    """Refuse fields that Core's tool would drop, which can widen the target: an
    ``entity_id`` beside a ``domain`` would act on the whole domain. The schema
    Core publishes refuses a field it does not declare and most blank ones; the
    other blank ones ha-mcp withholds."""
    tool.parameters(args)
    if blank := [key for key in args if intent.is_blank_slot_value(args[key])]:
        raise _Withheld(blank_fields=blank)


async def _run(
    api: llm.APIInstance, tool: llm.IntentTool, call: _ControlCall
) -> dict[str, Any]:
    """Core's answer to the tool's call, on the entities ``call`` keeps."""
    args = call.watched.args
    _check_fields(tool, args)
    handler = _handler(call.hass, tool)
    if isinstance(handler, intent.DynamicServiceIntentHandler):
        with _narrowed(tool, handler, call) as narrowed:
            api.tools = [narrowed]
            answer = await _call_tool(api, tool.name, args)
    else:
        matched = _check_target(handler, args, call)
        call.named = [state.entity_id for state in matched]
        call.await_states(matched)
        # Only until Core answers: a later report can be a poll's.
        call.watched.any_context = True
        try:
            answer = await _call_tool(api, tool.name, args)
        finally:
            call.watched.any_context = False
    # A handler may act on fewer than it matched, as resuming media does.
    acted_on = _acted_on(answer, call)
    call.watched.pending = {
        entity_id: expected
        for entity_id, expected in call.watched.pending.items()
        if entity_id in acted_on
    }
    return answer


async def _call_tool(
    api: llm.APIInstance, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    result = await api.async_call_tool(llm.ToolInput(tool_name=name, tool_args=args))
    return dict(result.data)


@contextmanager
def _narrowed(
    tool: llm.IntentTool,
    handler: intent.DynamicServiceIntentHandler,
    call: _ControlCall,
) -> Iterator[llm.IntentTool]:
    """``tool`` on a copy of Core's handler that acts only on what ``call``
    keeps. Core matches the target and acts in one call, and takes no list of
    entities to leave out."""
    narrowed = copy.copy(handler)
    narrowed.intent_type = f"{handler.intent_type}_{ulid_now()}"
    if call.deadline is not None:
        # Core drops an error that comes after this time.
        narrowed.service_timeout = call.time_left()

    async def handle_states(
        intent_obj: intent.Intent,
        match_result: intent.MatchTargetsResult,
        match_constraints: intent.MatchTargetsConstraints,
        match_preferences: intent.MatchTargetsPreferences | None = None,
    ) -> intent.IntentResponse:
        # Core takes the name "all" as no name.
        kept = call.keep(match_result.states, match_constraints.name)
        if not kept:
            raise _Withheld
        match_result.states = kept
        call.await_states(kept)
        return await type(handler).async_handle_states(
            narrowed, intent_obj, match_result, match_constraints, match_preferences
        )

    async def call_service(
        domain: str, service: str, intent_obj: intent.Intent, state: State
    ) -> None:
        try:
            await type(handler).async_call_service(
                narrowed, domain, service, intent_obj, state
            )
        except Exception as err:
            call.failed[state.entity_id] = str(err) or type(err).__name__
            raise

    narrowed.async_handle_states = handle_states  # type: ignore[method-assign]
    narrowed.async_call_service = call_service  # type: ignore[method-assign]
    narrowed_tool = copy.copy(tool)
    narrowed_tool.intent_type = narrowed.intent_type
    async_register_intent(call.hass, narrowed)
    try:
        yield narrowed_tool
    finally:
        intent.async_remove(call.hass, narrowed.intent_type)


def _check_target(
    handler: intent.IntentHandler, args: dict[str, Any], call: _ControlCall
) -> list[State]:
    """The states the target matches, for a handler that cannot be narrowed;
    withholds a call whose target holds an entity to leave out. Core's matcher is asked
    without the features and states the handler also wants, so it finds at
    least what the handler would."""
    # A tool that must have an area works on it, as a vacuum cleaning a room.
    required = {
        str(key)
        for key in handler.slot_schema or ()
        if isinstance(key, probatio.Required)
    }
    constraints = intent.MatchTargetsConstraints(
        name=args.get("name"),
        area_name=None if "area" in required else args.get("area"),
        floor_name=args.get("floor"),
        domains=handler.platforms,
        assistant="conversation",
        allow_duplicate_names=True,
    )
    states = intent.async_match_targets(call.hass, constraints).states
    kept = call.keep(states, constraints.name)
    if len(kept) < len(states):
        raise _Withheld(entities=sorted(state.entity_id for state in kept))
    return kept


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="assist_control",
        schema={
            vol.Inclusive("tool", "call"): str,
            vol.Inclusive("args", "call"): dict,
            vol.Optional("confirm", default=False): bool,
            vol.Optional("timeout", default=0): vol.All(
                vol.Any(int, float), vol.Range(min=0, max=CALL_SERVICE_MAX_TIMEOUT)
            ),
            # Service -> the state that confirms it, as ha_call_service has them.
            vol.Optional("service_states", default=dict): {str: str},
            # Entity ids the call must not reach through its target.
            vol.Optional("hidden", default=list): [str],
        },
        handler=_assist_control,
    ),
)
