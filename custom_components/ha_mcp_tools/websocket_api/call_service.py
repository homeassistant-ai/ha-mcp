"""The ``call_action`` write command: an action run by Core's own tool.

The call goes to ``homeassistant__call_action``, the tool of Core's Home
Assistant LLM API, which validates, renders and runs it as a script step does:
its target, its errors and its response are Core's. Beside that answer the
command reports what only Core's event bus shows: the context the call ran
under, whether it reached the action, and the states of what it reached.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import probatio
import voluptuous as vol
from homeassistant.components.homeassistant.llm import TEMPLATE_RENDER_TIMEOUT
from homeassistant.const import (
    CONF_EXCLUDE,
    ENTITY_MATCH_ALL,
    EVENT_CALL_SERVICE,
    EVENT_STATE_CHANGED,
    EVENT_STATE_REPORTED,
    STATE_OFF,
    STATE_ON,
    TargetKey,
)
from homeassistant.core import (
    DOMAIN as HOMEASSISTANT_DOMAIN,
)
from homeassistant.core import (
    Context,
    Event,
    HomeAssistant,
    State,
    callback,
    split_entity_id,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.entity import ToggleEntity
from homeassistant.helpers.entity_platform import async_get_platforms
from homeassistant.helpers.group import get_entity_ids, get_group_entities
from homeassistant.helpers.service import (
    async_get_all_descriptions,
    async_prepare_call_from_config,
)
from homeassistant.helpers.target import (
    TargetSelection,
    async_extract_excluded_entity_ids,
    async_extract_referenced_entity_ids,
)
from homeassistant.helpers.template import Template, is_template_string

from ..component_command import ComponentCommand
from ..const import DOMAIN
from ..core_tool import _raised, call_core_tool
from .constants import CALL_SERVICE_MAX_TIMEOUT, ENTITY_COMPONENTS_KEY
from .registry import _state_as_dict

# All ws_* modules log through the websocket_api logger, so one logger
# setting covers the whole command surface.
_LOGGER = logging.getLogger(__package__)

_TARGET_FIELDS = (*TargetKey, CONF_EXCLUDE)


@dataclass(frozen=True)
class _Target:
    """What a call reaches, as Core resolves its target just before the call."""

    # None when that is not known: Core refuses the target or keeps no entity
    # list for the action, and the reply then claims nothing about it.
    entities: frozenset[str] | None = None
    # Reached through a device, area, floor or label, or by "all".
    expanded: bool = False
    # Named entities the action is not offered for: Core leaves them out.
    not_applicable: frozenset[str] = frozenset()
    missing: dict[str, list[str]] = field(default_factory=dict)
    # Targeted group -> its members the call leaves out, but the group reaches.
    overreach: dict[str, list[str]] = field(default_factory=dict)


@dataclass
class _Call:
    """An action call and what the event bus showed of it."""

    args: dict[str, Any]
    context: Context
    target: _Target = _Target()
    # Targets whose new state is still awaited -> the state that confirms, or
    # None when any write does that passes ``checks``.
    pending: dict[str, str | None] = field(default_factory=dict)
    # Pending target -> what it must show besides that state.
    checks: dict[str, Callable[[State], bool]] = field(default_factory=dict)
    settled: asyncio.Event = field(default_factory=asyncio.Event)
    reached_action: bool = False
    changed: dict[str, State] = field(default_factory=dict)

    def saw_write(self, state: State) -> None:
        """A targeted entity wrote ``state``; settled once all of them did."""
        if state.entity_id not in self.pending:
            return
        check = self.checks.get(state.entity_id)
        if check is not None and not check(state):
            return
        if self.pending[state.entity_id] in (None, state.state):
            del self.pending[state.entity_id]
            if not self.pending:
                self.settled.set()


async def _call_action(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Run the action: Core's answer whole, with what was seen of it beside. A
    call that would change a group member it spares is not run and answers with
    ``overreach`` alone."""
    _refuse_reserved_domain(msg["action"].partition(".")[0])
    call = _Call(
        args={key: msg[key] for key in ("action", "target", "data") if key in msg},
        context=msg["ha_mcp_context"],
    )
    call.target = await _resolve(hass, call, frozenset(msg["hidden"]))
    if call.target.overreach:
        return {"overreach": call.target.overreach}
    targets = call.target.entities or frozenset()
    if msg["confirm"]:
        for entity_id in targets:
            if hass.states.get(entity_id) is not None:
                _await_write(hass, call, entity_id, msg.get("expected_state"))
    stop_observing = _observe(hass, call)
    try:
        ok, answer = await _run(hass, call)
        if ok:
            await _await_states(hass, call, msg["timeout"])
    finally:
        stop_observing()
    states = {
        **call.changed,
        **{
            entity_id: state
            for entity_id in targets
            if (state := hass.states.get(entity_id)) is not None
        },
    }
    return {
        "ok": ok,
        "answer": answer,
        "context_id": call.context.id,
        "reached_action": call.reached_action,
        "states": [_state_as_dict(state) for state in states.values()],
        "targets": None if call.target.entities is None else sorted(targets),
        "expanded": call.target.expanded,
        "not_applicable": sorted(call.target.not_applicable),
        "missing": call.target.missing,
        "unconfirmed": sorted(call.pending),
    }


def _refuse_reserved_domain(domain: str) -> None:
    """The component's own services are never callable through it: the server is
    an administrator, and ``get_caller_token`` would open the file services."""
    if domain.strip().lower() == DOMAIN:
        raise HomeAssistantError(
            "the ha_mcp_tools domain is not callable through call_action; "
            "use the dedicated ha_* tools"
        )


async def _resolve(hass: HomeAssistant, call: _Call, hidden: frozenset[str]) -> _Target:
    """Resolve the call's target with Core's helpers, leaving ``hidden`` out."""
    try:
        wanted, every = await _selection(hass, call.args)
        if not every and not wanted.has_any_target:
            return _Target()
        found = async_extract_referenced_entity_ids(hass, wanted)
        excluded = async_extract_excluded_entity_ids(hass, wanted)
    except HomeAssistantError, probatio.Invalid, TypeError:
        return _Target()  # Core's tool refuses the same target, in its own words
    domain = call.args["action"].partition(".")[0]
    if every:
        # An integration's own action runs on its entities in other domains.
        indirect = {
            *hass.states.async_entity_ids(domain),
            *(
                entity_id
                for platform in async_get_platforms(hass, domain)
                for entity_id in platform.entities
            ),
        } - excluded
        if not indirect:
            return _Target()
    else:
        indirect = found.indirectly_referenced
    declared = await _declares_target(hass, call.args["action"])
    if declared:
        indirect = await _applicable(hass, call.args["action"], indirect)
    named = {eid for eid in found.referenced if hass.states.get(eid) is not None}
    reached = await _applicable(hass, call.args["action"], named) if declared else named
    # An area's group entity would pass the action on to its hidden member.
    kept = {eid for eid in indirect if not ({eid} | _members(hass, eid)) & hidden}
    if kept != indirect or named & hidden:
        _set_target(call.args, (found.referenced - hidden) | kept)
    if every and not declared:
        return _Target()  # which of the integration's entities it runs on is unknown
    targets = frozenset(reached - hidden | kept)
    missing = {
        "entity": found.referenced - named,
        "device": found.missing_devices,
        "area": found.missing_areas,
        "floor": found.missing_floors,
        "label": found.missing_labels,
    }
    return _Target(
        entities=targets,
        expanded=every
        or bool(found.referenced_devices or found.referenced_areas)
        or bool(wanted.label_ids or wanted.floor_ids),
        not_applicable=frozenset(named - reached - hidden),
        missing={kind: sorted(ids) for kind, ids in missing.items() if ids},
        overreach=_overreach(hass, targets, wanted.entity_ids, kept, excluded)
        if declared
        else {},
    )


async def _selection(
    hass: HomeAssistant, args: dict[str, Any]
) -> tuple[TargetSelection, bool]:
    """The target as Core reads it, and whether it is "all". Its templates are
    rendered in ``args`` too: one like ``random`` would give Core another target
    than the one judged here."""
    # Core renders the names in ``data`` too, so a templated one may be a target's.
    data: dict[Any, Any] = {}
    for name, value in args.get("data", {}).items():
        if is_template_string(name):
            await _check_render_time(hass, name)
            data[Template(name, hass).async_render()] = value
        else:
            data[name] = value
    # Only the target is prepared: other values are Core's tool's to render.
    config: dict[str, Any] = {
        "action": args["action"],
        "data": {key: value for key, value in data.items() if key in _TARGET_FIELDS},
    }
    if target := args.get("target"):
        config["target"] = target
    await _check_render_time(hass, [config["data"], target])
    prepared = async_prepare_call_from_config(hass, config, validate_config=True)
    rendered, aimed = prepared["service_data"] or {}, prepared["target"] or {}
    if data:
        args["data"] = {**data, **rendered}
    if aimed:
        args["target"] = aimed
    selection = {**rendered, **aimed}
    if TargetKey.ENTITY_ID in selection:
        selection[TargetKey.ENTITY_ID] = cv.comp_entity_ids(
            selection[TargetKey.ENTITY_ID]
        )
    every = selection.get(TargetKey.ENTITY_ID) == ENTITY_MATCH_ALL
    return TargetSelection(selection), every


async def _check_render_time(hass: HomeAssistant, value: Any) -> None:
    """Render the templates in ``value`` in a thread first, as Core's tool does:
    a slow one would stop Home Assistant."""
    if isinstance(value, dict):
        value = [*value, *value.values()]
    if isinstance(value, list):
        for item in value:
            await _check_render_time(hass, item)
    elif isinstance(value, str) and await Template(
        value, hass
    ).async_render_will_timeout(TEMPLATE_RENDER_TIMEOUT, strict=True):
        raise HomeAssistantError(f"{value} takes too long to render")


async def _declares_target(hass: HomeAssistant, action: str) -> bool:
    """Whether the action's description says which entities it acts on. Without
    that it may only read or poll them, so a group is not known to pass it on."""
    domain, _, service = action.partition(".")
    description = (await async_get_all_descriptions(hass)).get(domain, {})
    target = description.get(service, {}).get("target")
    return target is not None and (not target or "entity" in target)


async def _applicable(
    hass: HomeAssistant, action: str, entity_ids: set[str]
) -> set[str]:
    """Those of ``entity_ids`` that Core runs ``action`` on."""
    # Imported here: it pulls in the automation helpers.
    from homeassistant.components.websocket_api.automation import (
        async_get_services_for_target,
    )

    domain, _, service = action.partition(".")
    applicable = set()
    for entity_id in entity_ids:
        # homeassistant.turn_off names no entities, and Core skips those whose
        # own domain has no such action.
        if domain == HOMEASSISTANT_DOMAIN and not hass.services.has_service(
            split_entity_id(entity_id)[0], service
        ):
            continue
        if action in await async_get_services_for_target(
            hass, {TargetKey.ENTITY_ID: [entity_id]}, expand_group=False
        ):
            applicable.add(entity_id)
    return applicable


def _set_target(args: dict[str, Any], entity_ids: set[str]) -> None:
    """Target exactly ``entity_ids``. An ``exclude`` would not do: excluding a
    group that Core expands takes its other members out too."""
    if "data" in args:
        args["data"] = {
            key: value
            for key, value in args["data"].items()
            if key not in _TARGET_FIELDS
        }
    args["target"] = {TargetKey.ENTITY_ID.value: sorted(entity_ids)}


def _overreach(
    hass: HomeAssistant,
    targets: frozenset[str],
    named: set[str],
    indirect: set[str],
    excluded: set[str],
) -> dict[str, list[str]]:
    """The targeted groups that would reach a member the call means to spare:
    one it excludes, or one missing from the members it names beside the group.

    A light group or a Hue room passes an action on to all its members, and
    neither ``exclude`` nor naming the others stops that.
    """
    found = {}
    for group in targets | named:
        members = _members(hass, group)
        spared = members & excluded if group in targets else set()
        if group in named and members & named:
            covered = named.union(
                indirect, *(_members(hass, other) for other in named - {group})
            )
            spared |= {eid for eid in members - covered if not _members(hass, eid)}
        if spared:
            found[group] = sorted(spared)
    return found


def _members(hass: HomeAssistant, entity_id: str) -> set[str]:
    """Every entity Core lists in the group ``entity_id``, nested ones too."""
    members: set[str] = set()
    unread = [entity_id]
    while unread:
        current = unread.pop()
        entity = get_group_entities(hass).get(current)
        listed = (
            entity.group.member_entity_ids
            if entity is not None and entity.group is not None
            else get_entity_ids(hass, current)
        )
        # Other entities keep a single id of their own under the same attribute.
        new = set() if isinstance(listed, str) else {*listed} - members - {entity_id}
        members |= new
        unread.extend(new)
    return members


def _await_write(
    hass: HomeAssistant, call: _Call, entity_id: str, expected: str | None
) -> None:
    """Await ``expected``, or any write without it. An entity to which Core
    gives no on/off state is asked whether it is on if it can tell (a camera is
    idle when it is off), and confirmed "on" by any write if it cannot (a climate
    entity turns on to its HVAC mode)."""
    call.checks.pop(entity_id, None)
    component = hass.data.get(ENTITY_COMPONENTS_KEY, {}).get(
        entity_id.split(".", maxsplit=1)[0]
    )
    entity = component.get_entity(entity_id) if component else None
    if expected in (STATE_ON, STATE_OFF) and not (
        entity is None or isinstance(entity, ToggleEntity)
    ):
        if hasattr(entity, "is_on"):
            turned_on = expected == STATE_ON
            call.checks[entity_id] = lambda _: entity.is_on is turned_on
            expected = None
        elif expected == STATE_ON:
            expected = None
    call.pending[entity_id] = expected


def _observe(hass: HomeAssistant, call: _Call) -> Callable[[], None]:
    """Watch the call's context and targets until the returned stop is called."""

    @callback
    def reached(event: Event[Any]) -> None:
        if event.context.id == call.context.id:
            call.reached_action = True

    @callback
    def wrote(event: Event[Any]) -> None:
        if (state := event.data["new_state"]) is None:
            return
        if event.context.id == call.context.id:
            call.changed[state.entity_id] = state
        elif event.event_type == EVENT_STATE_REPORTED:
            return  # a poll that found nothing new says nothing about the call
        call.saw_write(state)

    @callback
    def is_awaited(data: Any) -> bool:
        return data["entity_id"] in call.pending

    stops = [
        hass.bus.async_listen(EVENT_CALL_SERVICE, reached),
        hass.bus.async_listen(EVENT_STATE_CHANGED, wrote),
        # A write that repeats the state: a call that had nothing to change.
        hass.bus.async_listen(EVENT_STATE_REPORTED, wrote, is_awaited),
    ]

    def stop() -> None:
        for unsubscribe in stops:
            unsubscribe()

    return stop


async def _run(hass: HomeAssistant, call: _Call) -> tuple[bool, dict[str, Any]]:
    """Hand the call to Core's tool: ``(True, answer)`` or ``(False, error)``."""
    try:
        return await call_core_tool(
            hass, call.context, "homeassistant__call_action", call.args
        )
    except Exception as err:
        # Another integration's code: its failure is the call's answer.
        _LOGGER.warning("Action %s raised", call.args["action"], exc_info=True)
        return False, _raised(err)


async def _await_states(hass: HomeAssistant, call: _Call, timeout: float) -> None:
    """Wait up to ``timeout`` for the targets still pending."""
    for entity_id, expected in list(call.pending.items()):
        state = hass.states.get(entity_id)
        if state is not None and (expected is not None or entity_id in call.checks):
            call.saw_write(state)
    if not call.pending:
        return
    try:
        async with asyncio.timeout(timeout):
            await call.settled.wait()
    except TimeoutError:
        pass  # the call landed; what is still pending is reported as such


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="call_action",
        schema={
            vol.Required("action"): str,
            vol.Optional("target"): dict,
            vol.Optional("data"): dict,
            vol.Optional("confirm", default=False): bool,
            # The state that confirms; without it, any write does.
            vol.Optional("expected_state"): vol.Any(str, None),
            vol.Required("timeout"): vol.All(
                vol.Any(int, float), vol.Range(min=0, max=CALL_SERVICE_MAX_TIMEOUT)
            ),
            # Entity ids the call must not reach through its target.
            vol.Optional("hidden", default=list): [str],
        },
        handler=_call_action,
    ),
)
