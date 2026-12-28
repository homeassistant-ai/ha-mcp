"""The ``assist_control`` command: Assist's device control tools, for ``ha_call_assist``.

The tools are the intent tools of Core's Assist LLM API, called in process as
the command's user: their fields, how they match a target, what they do and
what they refuse are Core's. This module says which of them are offered, and
runs one on a view of the home without what ha-mcp must not act on: hidden
entities, and the automations, scripts and scenes that have their own tools.
Core does not find those, and says so itself.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, cast

import probatio
import voluptuous as vol
from homeassistant.components.intent_script.helpers import ScriptIntentHandler
from homeassistant.components.todo import DOMAIN as TODO_DOMAIN
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ENTITY_MATCH_ALL,
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
)
from homeassistant.core import (
    Context,
    Event,
    HomeAssistant,
    ServiceResponse,
    State,
    callback,
    valid_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent, llm
from homeassistant.helpers.intent import async_register as async_register_intent
from homeassistant.loader import async_get_issue_integration
from homeassistant.util.ulid import ulid_now

from ..component_command import ComponentCommand
from ..config_file_items import _DOMAINS as _CONFIG_DOMAINS
from ..core_contract import tool_row
from ..core_tool import _raised, llm_context
from .call_service import _await_states, _await_write, _Call, _members, _observe
from .constants import CALL_SERVICE_MAX_TIMEOUT
from .registry import _state_as_dict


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
    # Entities the call names, by ID, name or alias.
    named: frozenset[str] = frozenset()
    # Entities with a name that reads as the ID of another.
    namesakes: frozenset[str] = frozenset()
    # What Core's tool called a service on.
    targets: set[str] = field(default_factory=set)
    # Entity -> why the action on it failed, which Core only logs.
    failed: dict[str, str] = field(default_factory=dict)
    # What wrote its state while Core's tool ran.
    wrote: set[str] = field(default_factory=set)

    def offers(self, entity_id: str) -> bool:
        """Whether the call may act on ``entity_id``."""
        if entity_id in self.namesakes:
            return False
        members = _members(self.hass, entity_id)
        if any(
            eid.partition(".")[0] in _CONFIG_DOMAINS for eid in (entity_id, *members)
        ):
            return False
        # A named group acts on all its members, as with ha_call_service.
        reached = {entity_id} if entity_id in self.named else {entity_id, *members}
        return not reached & self.hidden

    def time_left(self) -> float:
        if self.deadline is None:
            return 0
        return max(0, self.deadline - self.hass.loop.time())

    def expect(self, service: str, data: dict[str, Any]) -> list[str]:
        """The entities ``service`` is about to act on, awaited from now on: the
        end state of a service that sets nothing else, any write for another.
        The last one counts, as setting a humidifier first turns it on, and it
        is confirmed only by a write that shows both."""
        named = data.get(ATTR_ENTITY_ID, [])
        entity_ids = [named] if isinstance(named, str) else [*named]
        self.targets.update(entity_ids)
        if self.deadline is not None:
            bare = data.keys() == {ATTR_ENTITY_ID}
            expected = self.service_states.get(service) if bare else None
            for entity_id in entity_ids:
                self.watched.settled.clear()
                earlier = self.watched.pending.get(entity_id)
                _await_write(self.hass, self.watched, entity_id, expected)
                if earlier is not None:
                    self.watched.checks[entity_id] = _shows(earlier, data)
        return entity_ids

    def fail(self, entity_ids: list[str], reason: str) -> None:
        """``entity_ids`` are not controlled, so they are not awaited either."""
        self.failed.update(dict.fromkeys(entity_ids, reason))
        for entity_id in entity_ids:
            self.watched.pending.pop(entity_id, None)
            self.watched.checks.pop(entity_id, None)
        if not self.watched.pending:
            self.watched.settled.set()

    @callback
    def heard_report(self, event: Event[Any]) -> None:
        self.wrote.add(event.data["entity_id"])


def _shows(state: str, data: dict[str, Any]) -> Callable[[State], bool]:
    """Whether an entity is in ``state`` with the values that ``data`` sets."""
    values = {key: data[key] for key in data if key != ATTR_ENTITY_ID}

    def shows(now: State) -> bool:
        return now.state == state and all(
            now.attributes.get(key) == value for key, value in values.items()
        )

    return shows


class _View:
    """``part`` of Core, as is but for what a subclass defines."""

    def __init__(self, part: Any, call: _ControlCall) -> None:
        self._part = part
        self._call = call

    def __getattr__(self, name: str) -> Any:
        return getattr(self._part, name)


class _States(_View):
    """The states Core's tools look for their target in."""

    def async_all(
        self, domain_filter: str | Iterable[str] | None = None
    ) -> list[State]:
        states: list[State] = self._part.async_all(domain_filter)
        return [state for state in states if self._call.offers(state.entity_id)]


class _Services(_View):
    """The services Core's tools act with."""

    async def async_call(
        self,
        domain: str,
        service: str,
        service_data: dict[str, Any] | None = None,
        blocking: bool = False,
        context: Context | None = None,
        target: dict[str, Any] | None = None,
        return_response: bool = False,
    ) -> ServiceResponse:
        call = self._call
        entity_ids = call.expect(service, {**(service_data or {}), **(target or {})})
        try:
            return await self._part.async_call(  # type: ignore[no-any-return]
                domain,
                service,
                service_data,
                blocking,
                # Core's thermostat tool passes none on.
                context or call.watched.context,
                target,
                return_response,
            )
        except Exception as err:
            call.fail(entity_ids, str(err) or type(err).__name__)
            raise


class _Home(_View):
    """Home Assistant, as Core's tools see it in ``call``."""

    def __init__(self, hass: HomeAssistant, call: _ControlCall) -> None:
        super().__init__(hass, call)
        self.states = _States(hass.states, call)
        self.services = _Services(hass.services, call)


def _handler(hass: HomeAssistant, tool: llm.IntentTool) -> intent.IntentHandler:
    """What Core runs for ``tool``, looked up by its intent."""
    return next(h for h in intent.async_get(hass) if h.intent_type == tool.intent_type)


def _offered(hass: HomeAssistant, tools: list[llm.Tool]) -> list[llm.IntentTool]:
    """Core's intent tools that act on an entity of this home, by its name.

    Core's metadata tells them apart: a script is no intent tool, an intent
    script is marked as reaching outside, and a tool without a ``name`` targets
    no entity, as cancelling all timers. An intent script that replaces one of
    Core's intents keeps the metadata, so the handler is checked too. To-do
    lists, which nothing tells from devices, have their own ha-mcp tools. A
    custom integration's tool could run anything, ha-mcp's tools included.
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


def _matched(hass: HomeAssistant, name: Any) -> tuple[frozenset[str], frozenset[str]]:
    """What ``name`` names, and what Core would match by it besides. One that has the form of an entity ID
    stands for no other entity: the policy gate judged it as that ID
    (policy/assist_calls.py)."""
    # Core's service intents take the name "all" as no name.
    if not isinstance(name, str) or name == ENTITY_MATCH_ALL or not name.strip():
        return frozenset(), frozenset()
    constraints = intent.MatchTargetsConstraints(name=name, allow_duplicate_names=True)
    matched = frozenset(
        state.entity_id
        for state in intent.async_match_targets(hass, constraints).states
    )
    if not valid_entity_id(name):
        return matched, frozenset()
    return matched & {name}, matched - {name}


async def _assist(call: _ControlCall) -> llm.APIInstance:
    """Core's Assist API, on the home as ``call`` sees it."""
    apis = llm.async_get_apis(call.hass)
    api = copy.copy(next(api for api in apis if api.id == llm.LLM_API_ASSIST))
    api.hass = cast(HomeAssistant, _Home(call.hass, call))
    return await llm.async_get_authorized_api_instance(
        api, llm_context(call.hass, call.watched.context)
    )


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
    as one it does not have. ``read`` answers with the fields of a call that
    Core takes as given, for the server's policy gate.
    """
    if "read" in msg:
        return {"given": _given(msg["read"])}
    args = msg.get("args", {})
    context = msg["ha_mcp_context"]
    named, namesakes = _matched(hass, args.get("name"))
    call = _ControlCall(
        hass,
        _Call(args=args, context=context),
        hidden=frozenset(msg["hidden"]),
        deadline=hass.loop.time() + msg["timeout"] if msg["confirm"] else None,
        service_states=msg["service_states"],
        named=named,
        namesakes=namesakes,
    )
    api = await _assist(call)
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
    stops = [
        _observe(hass, call.watched),
        hass.bus.async_listen(EVENT_STATE_CHANGED, call.heard_report),
        hass.bus.async_listen(EVENT_STATE_REPORTED, call.heard_report, _always),
    ]
    unread: dict[str, Any] = {}
    try:
        unread = _check_fields(tool, args)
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
    except HomeAssistantError as err:
        if unread:
            return {"raised": _raised(err), "refused": True, "unread": unread}
        return {
            "raised": _failure(err),
            "refused": _sent_nothing(err, call),
            "failed": call.failed,
        }
    finally:
        for stop in stops:
            stop()
    return {
        "result": answer,
        "context_id": context.id,
        "states": [
            _state_as_dict(state)
            for entity_id in _acted_on(answer, call)
            if (state := hass.states.get(entity_id)) is not None
        ],
        "unconfirmed": sorted(call.watched.pending),
        # Core can refuse every entity of an area and still answer with the area.
        "refused": bool(call.failed) and not call.watched.reached_action,
        "failed": call.failed,
    }


@callback
def _always(_: Any) -> bool:
    """The filter Core asks a listener for reported states for."""
    return True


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
    return listed or sorted(call.targets - call.failed.keys())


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
    """Whether Core refused the call before it acted. A tool that calls no
    service may have acted when something below it raised."""
    return not call.watched.reached_action and err.__cause__ is None


async def _run(
    api: llm.APIInstance, tool: llm.IntentTool, call: _ControlCall
) -> dict[str, Any]:
    """Core's answer to the tool's call, on the entities ``call`` offers."""
    with _heard(tool, call) as heard:
        api.tools = [heard]
        answer = await _call_tool(api, tool.name, call.watched.args)
    if call.deadline is not None:
        # Core's relative volume calls no service, and a player may report later.
        for entity_id in {*_acted_on(answer, call)} - call.targets - call.wrote:
            call.watched.pending[entity_id] = None
    return answer


def _given(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` without the ones Core takes as not given."""
    return {
        key: value
        for key, value in args.items()
        if not intent.is_blank_slot_value(value)
    }


def _check_fields(tool: llm.IntentTool, args: dict[str, Any]) -> dict[str, Any]:
    """Check ``args`` with the schema Core publishes for the tool. Its handler
    drops a field it does not know, and an ``entity_id`` beside a ``domain``
    would act on the whole domain.

    Returns the published schema of each field whose value crashes Core's own
    check, as a list does its color check. Core's tool runs the same check
    before it acts, and answers with an error of its own."""
    declared = _fields(tool)
    undeclared = {key: value for key, value in args.items() if key not in declared}
    given = _given(args) | undeclared
    try:
        tool.parameters(given)
    except AttributeError, TypeError:
        return {key: declared[key] for key in given if _crashes(tool, key, given[key])}
    return {}


def _crashes(tool: llm.IntentTool, key: str, value: Any) -> bool:
    try:
        tool.parameters({key: value})
    except AttributeError, TypeError:
        return True
    except probatio.Invalid:
        pass  # it was read, and refused
    return False


async def _call_tool(
    api: llm.APIInstance, name: str, args: dict[str, Any]
) -> dict[str, Any]:
    result = await api.async_call_tool(llm.ToolInput(tool_name=name, tool_args=args))
    return dict(result.data)


@contextmanager
def _heard(tool: llm.IntentTool, call: _ControlCall) -> Iterator[llm.IntentTool]:
    """``tool`` on a copy of Core's handler that tells ``call`` why it could not
    control an entity, which Core only logs. It listens as long as ``call``
    waits: Core's own drops an error that comes later than 0.2 seconds, and
    lists the entity as done."""
    handler = _handler(call.hass, tool)
    if not isinstance(handler, intent.DynamicServiceIntentHandler):
        yield tool
        return
    heard = copy.copy(handler)
    heard.intent_type = f"{handler.intent_type}_{ulid_now()}"
    if call.deadline is not None:
        heard.service_timeout = call.time_left()

    async def call_service(
        domain: str, service: str, intent_obj: intent.Intent, state: State
    ) -> None:
        try:
            await type(handler).async_call_service(
                heard, domain, service, intent_obj, state
            )
        except Exception as err:
            call.fail([state.entity_id], str(err) or type(err).__name__)
            raise

    heard.async_call_service = call_service  # type: ignore[method-assign]
    heard_tool = copy.copy(tool)
    heard_tool.intent_type = heard.intent_type
    async_register_intent(call.hass, heard)
    try:
        yield heard_tool
    except HomeAssistantError as err:
        # Core names the intent in some of its errors.
        err.args = tuple(
            arg.replace(heard.intent_type, handler.intent_type)
            if isinstance(arg, str)
            else arg
            for arg in err.args
        )
        raise
    finally:
        intent.async_remove(call.hass, heard.intent_type)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="assist_control",
        schema={
            vol.Inclusive("tool", "call"): str,
            vol.Inclusive("args", "call"): dict,
            vol.Optional("read"): dict,
            vol.Optional("confirm", default=False): bool,
            vol.Optional("timeout", default=0): vol.All(
                vol.Any(int, float), vol.Range(min=0, max=CALL_SERVICE_MAX_TIMEOUT)
            ),
            # Service -> the state that confirms it, as ha_call_service has them.
            vol.Optional("service_states", default=dict): {str: str},
            # Entity ids Core is not shown: not listed for, matched or acted on.
            vol.Optional("hidden", default=list): [str],
        },
        handler=_assist_control,
    ),
)
