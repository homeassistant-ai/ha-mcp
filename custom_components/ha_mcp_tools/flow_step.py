"""One step of a Home Assistant flow, for ``ha_mcp_tools/flow_step``.

Home Assistant serves its config, options, reconfigure, subentry and Repairs
fix flows to an LLM as tools of its Home Assistant LLM API
(``config__start_flow``, ``config__configure_flow``,
``repairs__start_fix_flow``, ``repairs__configure_fix_flow``). This command
calls them in process as the connection's user, so the step, its texts and
every refusal are Core's. It takes full flow, entry and subentry ids (or the
short ones Core hands out) and gives the ids it adds in full, and adds what
Core's formatter does not present: a step's submit label, menu option
descriptions, and the labels of translated selects and object selector
fields. Beside the step the reply carries Core's record of the open flow
(``flow``; without one the flow has ended), whether it ended in an abort
(``aborted``), the answers Core left out because the form hides their fields
(``hidden_answers``), the flows that appeared during the call (``new_flows``), the
entry or subentry a finished flow created, and, for a finished flow of an
existing entry, the entry's state once its reload has run (waited on for up
to ``RELOAD_WAIT_S``). It needs no ``mcp_server`` entry and no conversation
agent.

``ha_mcp_tools/config_entry_lookup`` is the lookup ``config__start_flow`` does for
an existing entry.
"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.data_entry_flow import FlowResultType

from .component_command import ComponentCommand
from .core_tool import call_core_tool
from .flow_record import flow_manager, flow_record
from .flow_strings import flow_domain, flow_strings, translations

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

_CONFIG_MANAGERS = ("config", "options", "subentries")
_REPAIRS = "repairs"
_KINDS = ("config", "options", "reconfigure", "subentry", "repair")
# How long a reply waits for the reload a changed entry gets.
RELOAD_WAIT_S = 20.0


def _qualified(prefix: str | None, full_id: str) -> str:
    """Core's ``<prefix>:<suffix>`` form of a full id. An id Core holds
    nothing under is sent as given, and Core's tool refuses it."""
    return f"{prefix}:{full_id}" if prefix else full_id


def _open_flow(
    hass: HomeAssistant, flow_id: str | None, managers: tuple[str, ...]
) -> tuple[str, dict[str, Any]] | None:
    """The manager holding ``flow_id`` and Core's record of the flow."""
    if flow_id is None:
        return None
    for name in managers:
        record = flow_record(hass, {"manager": name, "flow_id": flow_id})
        if record.pop("found"):
            return name, record
    return None


def _given(msg: dict[str, Any], **names: str) -> dict[str, Any]:
    """Core's argument name -> the request's value, for what the request has."""
    return {core: msg[ours] for core, ours in names.items() if ours in msg}


def _start_call(hass: HomeAssistant, msg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    kind = msg["kind"]
    if kind == "repair":
        args = _given(msg, domain="domain", issue_id="issue_id")
        return "repairs__start_fix_flow", args
    args = {
        "flow_type": kind,
        **_given(msg, domain="domain", subentry_type="subentry_type"),
    }
    if "entry_id" in msg:
        # Core takes the domain as part of the id, and refuses an entry that is
        # not of that domain.
        domain = args.pop("domain", None)
        entry = _entry(hass, msg["entry_id"])
        # An id Core handed out (``<domain>:<suffix>``) goes back unchanged.
        args["entry_id"] = (
            _qualified(domain or entry.domain, entry.entry_id)
            if entry and entry.entry_id == msg["entry_id"]
            else msg["entry_id"]
        )
        if "subentry_id" in msg:
            sub = entry.subentries.get(msg["subentry_id"]) if entry else None
            sub_type = sub.subentry_type if sub else None
            args["subentry_id"] = _qualified(sub_type, msg["subentry_id"])
    elif "subentry_id" in msg:
        args["subentry_id"] = msg["subentry_id"]
    return "config__start_flow", args


def _continue_call(
    hass: HomeAssistant,
    msg: dict[str, Any],
    held: tuple[str, dict[str, Any]] | None,
    held_id: str | None,
) -> tuple[str, dict[str, Any]]:
    args = _given(msg, user_input="user_input", next_step_id="next_step_id")
    if msg["action"] == "abort":
        args["abort"] = True
    flow_id = msg.get("flow_id")
    if msg["kind"] == "repair":
        tool = "repairs__configure_fix_flow"
    else:
        tool = "config__configure_flow"
        found = flow_domain(hass, held[0], held[1]["handler"]) if held else None
        if held and held_id and (domain := msg.get("domain")):
            # Core finds a flow by its domain and the end of its id, and refuses
            # one that is not of the domain the caller names.
            flow_id = _qualified(domain, held_id)
        # An id Core handed out (``<domain>:<suffix>``) goes back unchanged.
        elif flow_id is not None and ":" not in flow_id:
            prefix = found[0] if found else None
            if prefix is None and held and held[0] == "subentries":
                # Its parent entry is gone: Core ends such a flow under any prefix.
                prefix = str(held[1]["handler"][1])
            flow_id = _qualified(prefix, flow_id)
    if flow_id is not None:
        args["flow_id"] = flow_id
    return tool, args


def _resolved_flow_id(hass: HomeAssistant, short_id: str) -> str | None:
    """The full id of the open config, options or subentry flow Core names
    by ``short_id``; ``None`` when Core holds no such flow."""
    from homeassistant.components.config.llm import _resolve_short_flow_id
    from homeassistant.exceptions import HomeAssistantError

    try:
        _manager, flow = _resolve_short_flow_id(hass, short_id)
    except HomeAssistantError:
        return None
    return str(flow["flow_id"])


def _created_entry_id(hass: HomeAssistant, step: dict[str, Any]) -> str | None:
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.llm import async_resolve_short_config_entry_id

    if not isinstance(step.get("entry_id"), str):
        return None
    try:
        return async_resolve_short_config_entry_id(hass, step["entry_id"]).entry_id
    except HomeAssistantError:
        return None


def _entry(hass: HomeAssistant, entry_id: str | None) -> ConfigEntry | None:
    """The entry a full id, or one of Core's short ids, names."""
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers.llm import async_resolve_short_config_entry_id

    if not entry_id:
        return None
    if (entry := hass.config_entries.async_get_entry(entry_id)) is not None:
        return entry
    try:
        return async_resolve_short_config_entry_id(hass, entry_id)
    except HomeAssistantError:
        return None


def _start_entry(hass: HomeAssistant, msg: dict[str, Any]) -> ConfigEntry | None:
    """The existing entry a start names. Core can finish such a flow on its
    first step, and then no open flow names the entry."""
    if msg["action"] != "start" or msg["kind"] == "repair":
        return None
    return _entry(hass, msg.get("entry_id"))


def _subentry_parent(
    msg: dict[str, Any], held: tuple[str, dict[str, Any]] | None
) -> str | None:
    """The parent entry of this call's subentry flow, whose subentries are
    compared to name one the flow adds."""
    if msg["action"] == "start":
        return msg.get("entry_id") if msg["kind"] == "subentry" else None
    if held is None or held[0] != "subentries":
        return None
    return str(held[1]["handler"][0])


# The subentry a call adds is named by comparing the parent's subentries
# before and after it, so the calls for one parent run one at a time.
_PARENT_LOCKS: weakref.WeakValueDictionary[str, asyncio.Lock] = (
    weakref.WeakValueDictionary()
)


def _parent_lock(hass: HomeAssistant, parent: str | None) -> asyncio.Lock:
    entry = _entry(hass, parent)
    if entry is None:
        return asyncio.Lock()
    lock = _PARENT_LOCKS.get(entry.entry_id)
    if lock is None:
        lock = _PARENT_LOCKS[entry.entry_id] = asyncio.Lock()
    return lock


def _subentry_ids(hass: HomeAssistant, entry_id: str | None) -> set[str]:
    entry = _entry(hass, entry_id)
    return set(entry.subentries) if entry else set()


def _live_step(hass: HomeAssistant, manager: str, flow_id: str) -> Mapping[str, Any]:
    """The step the open flow is at, as its handler returned it to Core."""
    held = flow_manager(hass, manager)
    handler = held._progress.get(flow_id) if held is not None else None
    return getattr(handler, "cur_step", None) or {}


def _left_out(given: Mapping[str, Any], kept: Mapping[str, Any]) -> list[str]:
    """The fields of ``given`` missing from ``kept``, a section's as
    ``section.field``."""
    names: list[str] = []
    for name, value in given.items():
        if name not in kept:
            names.append(name)
        elif isinstance(value, Mapping) and isinstance(kept[name], Mapping):
            names += [f"{name}.{inner}" for inner in _left_out(value, kept[name])]
    return names


def _hidden_answers(
    hass: HomeAssistant,
    msg: dict[str, Any],
    held: tuple[str, dict[str, Any]] | None,
    flow_id: str | None,
) -> list[str]:
    """The answers Core drops without a word, because the form's ``visible``
    conditions hide their fields for the other answers."""
    from homeassistant import data_entry_flow

    # Private, but it is what Core runs on the answers. A flow must not fail
    # with it: a Core without it only leaves the dropped answers unnamed.
    strip = getattr(data_entry_flow, "_strip_hidden_fields", None)
    given = msg.get("user_input")
    if strip is None or not given or held is None or flow_id is None:
        return []
    schema = _live_step(hass, held[0], flow_id).get("data_schema")
    if schema is None:
        return []
    return _left_out(given, strip(schema, given)[1])


def _placeholders(
    hass: HomeAssistant, manager: str, flow_id: str, issue: Any
) -> dict[str, Any]:
    """What Core's formatter fills a step's texts with: the issue's
    placeholders beneath the live step's own."""
    step = _live_step(hass, manager, flow_id)
    issue_placeholders = (issue and issue.translation_placeholders) or {}
    return {**issue_placeholders, **(step.get("description_placeholders") or {})}


def _option_value(option: Any) -> str:
    return str(option["value"] if isinstance(option, dict) else option)


def _put_selector_labels(
    fields: list[dict[str, Any]], strings: dict[str, str], domain: str
) -> None:
    """``option_labels`` on a translated select and ``field_labels`` on a
    translated object selector, from Core's selector strings."""
    for field in fields:
        if field.get("type") == "expandable":
            _put_selector_labels(field.get("schema") or [], strings, domain)
            continue
        selector = field.get("selector")
        for kind, cfg in selector.items() if isinstance(selector, dict) else ():
            key = cfg.get("translation_key") if isinstance(cfg, dict) else None
            if key is None:
                continue
            prefix = f"component.{domain}.selector.{key}"
            if kind == "select":
                found = {
                    value: strings[f"{prefix}.options.{value}"]
                    for value in map(_option_value, cfg.get("options") or [])
                    if f"{prefix}.options.{value}" in strings
                }
                if found:
                    field["option_labels"] = found
            elif kind == "object":
                # A field's label is its ``name`` string, or, in the older
                # form Core's translations still accept, the string itself.
                labels = {
                    name: strings.get(f"{prefix}.fields.{name}.name")
                    or strings.get(f"{prefix}.fields.{name}")
                    for name in cfg.get("fields") or {}
                }
                found = {name: label for name, label in labels.items() if label}
                if found:
                    field["field_labels"] = found


async def _add_texts(
    hass: HomeAssistant,
    manager: str,
    record: dict[str, Any],
    flow_id: str,
    step: dict[str, Any],
) -> None:
    """Put the step texts Core's formatter does not present on ``step``."""
    from homeassistant.helpers import issue_registry as ir
    from homeassistant.helpers.llm import substitute_translation_placeholders

    handler, issue = record["handler"], None
    if manager == _REPAIRS:
        issue = ir.async_get(hass).async_get_issue(handler, record["issue_id"])
        domain: str | None = handler
    else:
        found = flow_domain(hass, manager, handler)
        domain = found[0] if found else None
    key = issue.translation_key if issue else None
    # Read before the await: another command can move the flow on meanwhile.
    filled = _placeholders(hass, manager, flow_id, issue)
    strings = await flow_strings(hass, manager, handler, key)
    if strings is None or domain is None:
        return
    trans, base = strings
    prefix = f"{base}.step.{step['step_id']}"
    if submit := trans.get(f"{prefix}.submit"):
        step["submit"] = substitute_translation_placeholders(submit, filled)
    descriptions = {
        option: substitute_translation_placeholders(text, filled)
        for option in step.get("menu_options") or ()
        if (text := trans.get(f"{prefix}.menu_option_descriptions.{option}"))
    }
    if descriptions:
        step["menu_option_descriptions"] = descriptions
    if step.get("fields"):
        selectors = await translations(hass, "selector", {domain})
        _put_selector_labels(step["fields"], selectors, domain)


def _caller_flow_id(hass: HomeAssistant, msg: dict[str, Any]) -> str | None:
    """The full id of the flow a continue or abort names: a short id is
    resolved (``None`` when Core holds no such flow); a repair flow's id is
    used as given."""
    flow_id = msg.get("flow_id")
    if flow_id is None or ":" not in flow_id or msg["kind"] == "repair":
        return flow_id
    return _resolved_flow_id(hass, flow_id)


def _open_flow_ids(hass: HomeAssistant) -> dict[str, list[str]]:
    """The open flows of every flow manager Core serves, by manager."""
    found: dict[str, list[str]] = {}
    for name in (*_CONFIG_MANAGERS, _REPAIRS):
        if (manager := flow_manager(hass, name)) is not None:
            found[name] = [flow["flow_id"] for flow in manager.async_progress()]
    return found


def _anchors(hass: HomeAssistant, *named: Any) -> set[str]:
    """The entry ids and integration domains among ``named`` (ids, domains and
    flow handlers), with the domain of each entry."""
    found: set[str] = set()
    for name in named:
        found |= {n for n in ([name] if isinstance(name, str) else name or ()) if n}
    for name in list(found):
        if (entry := _entry(hass, name)) is not None:
            found |= {entry.entry_id, entry.domain}
    return found


def _new_flows(
    hass: HomeAssistant, before: dict[str, list[str]], own: str | None, ours: set[str]
) -> list[dict[str, Any]]:
    """Core's records of the flows that appeared while the call ran, beside
    its own. Core's formatter drops a result's ``next_flow``, so which of
    them the call's flow handed over to is not known: ``same_target`` marks
    one that names the call's integration or entry (``ours``); any other may
    be a discovery or another caller's flow."""
    flows = []
    for name, ids in _open_flow_ids(hass).items():
        for flow_id in ids:
            if flow_id == own or flow_id in before.get(name, ()):
                continue
            record = flow_record(hass, {"manager": name, "flow_id": flow_id})
            if record.pop("found"):
                named = _anchors(hass, record.get("handler"), record.get("entry_id"))
                same = bool(named & ours)
                flows.append(
                    {"manager": name, "flow_id": flow_id, **record, "same_target": same}
                )
    return flows


async def _step_reply(
    hass: HomeAssistant,
    step: dict[str, Any],
    flow_id: str | None,
    managers: tuple[str, ...],
) -> dict[str, Any]:
    reply: dict[str, Any] = {
        "supported": True,
        "ok": True,
        "step": step,
        "aborted": step.get("type") == FlowResultType.ABORT,
    }
    held = _open_flow(hass, flow_id, managers)
    if held is not None:
        manager, record = held
        reply["flow"] = {"manager": manager, **record}
        # The steps Core's flow tools take input at.
        if (
            step.get("type") in (FlowResultType.FORM, FlowResultType.MENU)
            and flow_id is not None
        ):
            await _add_texts(hass, manager, record, flow_id, step)
    if (entry_id := _created_entry_id(hass, step)) is not None:
        reply["entry_id"] = step["entry_id"] = entry_id
    return reply


def _flow_entry(
    hass: HomeAssistant, held: tuple[str, dict[str, Any]] | None
) -> ConfigEntry | None:
    """The existing entry an open flow belongs to: an options or subentry
    flow's handler, a reconfigure or reauth flow's context."""
    if held is None:
        return None
    manager, record = held
    if manager == "options":
        entry_id = record["handler"]
    elif manager == "subentries":
        entry_id = record["handler"][0]
    else:
        entry_id = record["entry_id"]
    return hass.config_entries.async_get_entry(entry_id) if entry_id else None


async def entry_after(
    entry: ConfigEntry, modified_before: Any, setup: asyncio.Task[Any] | None = None
) -> dict[str, Any]:
    """The entry once ``setup`` and the reload Core started for it have finished
    (Core holds the entry's setup lock while it reloads), and whether it changed."""
    reply: dict[str, Any] = {"entry_id": entry.entry_id}
    try:
        async with asyncio.timeout(RELOAD_WAIT_S):
            if setup is not None:
                await asyncio.shield(setup)
            async with entry.setup_lock:
                pass
    except TimeoutError:
        reply["reload_pending"] = True
    reply["state"] = entry.state.value
    if entry.reason:  # Core's reason for a state that is not loaded.
        reply["reason"] = entry.reason
    reply["updated"] = entry.modified_at != modified_before
    return reply


def _record_reply(
    hass: HomeAssistant, flow_id: str | None, managers: tuple[str, ...]
) -> dict[str, Any]:
    """Core's record of ``flow_id`` as ``flow``, when Core holds the flow."""
    held = _open_flow(hass, flow_id, managers)
    found = {"flow": {"manager": held[0], **held[1]}} if held else {}
    return {"supported": True, **found}


async def async_flow_step(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Start, inspect, answer or abort a flow through Core's own flow tool."""
    # Core's id resolvers, imported before anything is written, so a Core that
    # moved them fails the call before it changes anything.
    from homeassistant.components.config.llm import (  # noqa: F401
        _resolve_short_flow_id,
    )
    from homeassistant.helpers.llm import (  # noqa: F401
        async_resolve_short_config_entry_id,
    )

    managers = (_REPAIRS,) if msg["kind"] == "repair" else _CONFIG_MANAGERS
    if msg["action"] == "record":
        # Nothing is sent to the flow, which Core would move on from a
        # progress step whose task has finished.
        return {"ok": True, **_record_reply(hass, _caller_flow_id(hass, msg), managers)}
    held, flow_id = None, None
    if msg["action"] == "start":
        tool, args = _start_call(hass, msg)
    else:
        flow_id = _caller_flow_id(hass, msg)
        held = _open_flow(hass, flow_id, managers)
        tool, args = _continue_call(hass, msg, held, flow_id)
    parent = _subentry_parent(msg, held)
    async with _parent_lock(hass, parent):
        return await _send(hass, msg, held, flow_id, managers, (tool, args), parent)


async def _send(
    hass: HomeAssistant,
    msg: dict[str, Any],
    held: tuple[str, dict[str, Any]] | None,
    flow_id: str | None,
    managers: tuple[str, ...],
    call: tuple[str, dict[str, Any]],
    parent: str | None,
) -> dict[str, Any]:
    """Send the step to Core's tool and build the reply."""
    tool, args = call
    before = _subentry_ids(hass, parent)
    open_before = _open_flow_ids(hass)
    entry = _flow_entry(hass, held) or _start_entry(hass, msg)
    modified_before = entry.modified_at if entry else None
    hidden = _hidden_answers(hass, msg, held, flow_id)
    ok, data = await call_core_tool(hass, msg["ha_mcp_context"], tool, args)
    if not ok:
        record = _record_reply(hass, flow_id, managers)
        return {"ok": False, "error": data, "hidden_answers": hidden, **record}
    answer = data["result"]
    if msg["action"] != "start":
        answer["flow_id"] = msg.get("flow_id")
    elif msg["kind"] == "repair":
        flow_id = answer["flow_id"]
    # A flow that already ended keeps the id Core gave it.
    elif (flow_id := _resolved_flow_id(hass, answer["flow_id"])) is not None:
        answer["flow_id"] = flow_id
    reply = await _step_reply(hass, answer, flow_id, managers)
    ours = _anchors(
        hass,
        msg.get("domain"),
        msg.get("entry_id"),
        held[1].get("handler") if held else None,
        reply.get("entry_id"),
    )
    reply["new_flows"] = _new_flows(hass, open_before, flow_id, ours)
    reply["hidden_answers"] = hidden
    if entry is not None and "flow" not in reply:
        reply["entry"] = await entry_after(entry, modified_before)
    if answer.get("type") == FlowResultType.CREATE_ENTRY and parent is not None:
        # Core's answer does not name the subentry it added.
        added = _subentry_ids(hass, parent) - before
        if len(added) == 1:
            reply["subentry_id"] = added.pop()
    return reply


async def _config_entry_lookup(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """The entry ``<domain>:<id>`` names. Core raises its own "not found" for
    an entry that is not of that domain."""
    from homeassistant.helpers.llm import async_resolve_short_config_entry_id

    entry = async_resolve_short_config_entry_id(hass, msg["entry_id"])
    return {"entry_id": entry.entry_id}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="config_entry_lookup",
        schema={vol.Required("entry_id"): str},
        handler=_config_entry_lookup,
    ),
    ComponentCommand(
        name="flow_step",
        schema={
            vol.Required("action"): vol.In(("start", "continue", "abort", "record")),
            vol.Required("kind"): vol.In(_KINDS),
            vol.Optional("domain"): str,
            vol.Optional("entry_id"): str,
            vol.Optional("subentry_type"): str,
            vol.Optional("subentry_id"): str,
            vol.Optional("issue_id"): str,
            vol.Optional("flow_id"): str,
            vol.Optional("user_input"): dict,
            vol.Optional("next_step_id"): str,
        },
        handler=async_flow_step,
    ),
)
