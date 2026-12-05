"""One step of a Home Assistant flow, for ``ha_mcp_tools/flow_step``.

Home Assistant 2026.12 serves its config, options, reconfigure, subentry and
Repairs fix flows to an LLM as tools of its Home Assistant LLM API
(``config__start_flow``, ``config__configure_flow``,
``repairs__start_fix_flow``, ``repairs__configure_fix_flow``). This command
calls them in process as the connection's user, so the step, its texts and
every refusal are Core's. It takes full flow, entry and subentry ids (or the
short ones Core hands out) and gives the ids it adds in full, and adds what
Core's formatter does not present: a step's submit label, menu option
descriptions, and the labels of translated selects and object selector
fields. Beside the step the reply carries Core's record of the open flow
(``flow``), the flows that appeared during the call (``new_flows``), the
entry or subentry a finished flow created, and, for a finished flow of an
existing entry, the entry's state once its reload has run (waited on for up
to ``RELOAD_WAIT_S``). It needs no ``mcp_server`` entry and no conversation
agent.
"""

from __future__ import annotations

import asyncio
import weakref
from typing import TYPE_CHECKING, Any, cast

from .const import DOMAIN
from .flow_format import _flow_domain, _flow_strings, translations
from .flow_record import flow_manager, flow_record

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import Context, HomeAssistant

WS_FLOW_STEP = "ha_mcp_tools/flow_step"
CAPABILITY = "flow_step"
_CONFIG_MANAGERS = ("config", "options", "subentries")
_REPAIRS = "repairs"
_KINDS = ("config", "options", "reconfigure", "subentry", "repair")
_OPEN_STEP_TYPES = ("form", "menu")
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
        entry = _entry(hass, msg["entry_id"])
        # An id Core handed out (``<domain>:<suffix>``) goes back unchanged.
        args["entry_id"] = (
            _qualified(entry.domain, entry.entry_id)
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
    hass: HomeAssistant, msg: dict[str, Any], held: tuple[str, dict[str, Any]] | None
) -> tuple[str, dict[str, Any]]:
    args = _given(msg, user_input="user_input", next_step_id="next_step_id")
    if msg["action"] == "abort":
        args["abort"] = True
    flow_id = msg.get("flow_id")
    if msg["kind"] == "repair":
        tool = "repairs__configure_fix_flow"
    else:
        tool = "config__configure_flow"
        found = _flow_domain(hass, held[0], held[1]["handler"]) if held else None
        # An id Core handed out (``<domain>:<suffix>``) goes back unchanged.
        if flow_id is not None and ":" not in flow_id:
            prefix = found[0] if found else None
            if prefix is None and held and held[0] == "subentries":
                # Its parent entry is gone: Core ends such a flow under any prefix.
                prefix = str(held[1]["handler"][1])
            flow_id = _qualified(prefix, flow_id)
    if flow_id is not None:
        args["flow_id"] = flow_id
    return tool, args


async def _call_core(
    hass: HomeAssistant, context: Context, tool: str, args: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    """Core's tool answer: ``(True, step)`` or ``(False, error data)``."""
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    llm_context = llm.LLMContext(
        platform=DOMAIN,
        context=context,
        language=hass.config.language,
        assistant="conversation",
        device_id=None,
    )
    try:
        api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)
        result = await api.async_call_tool(
            llm.ToolInput(tool_name=tool, tool_args=args)
        )
    except (HomeAssistantError, probatio.Invalid) as err:
        # The shape Core's chat log gives a tool call that raises.
        text = str(err)
        return False, {
            "error": type(err).__name__,
            **({"error_text": text} if text else {}),
        }
    if result.error or "error" in result.data:
        return False, dict(result.data)
    return True, cast(dict[str, Any], result.data["result"])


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
    from homeassistant.components.config.llm import _resolve_short_entry_id
    from homeassistant.exceptions import HomeAssistantError

    if not isinstance(step.get("entry_id"), str):
        return None
    try:
        return _resolve_short_entry_id(hass, step["entry_id"]).entry_id
    except HomeAssistantError:
        return None


def _entry(hass: HomeAssistant, entry_id: str | None) -> ConfigEntry | None:
    """The entry a full id, or one of Core's short ids, names."""
    from homeassistant.components.config.llm import _resolve_short_entry_id
    from homeassistant.exceptions import HomeAssistantError

    if not entry_id:
        return None
    if (entry := hass.config_entries.async_get_entry(entry_id)) is not None:
        return entry
    try:
        return _resolve_short_entry_id(hass, entry_id)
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


def _placeholders(
    hass: HomeAssistant, manager: str, flow_id: str, issue: Any
) -> dict[str, Any]:
    """What Core's formatter fills a step's texts with: the issue's
    placeholders beneath the live step's own."""
    held = flow_manager(hass, manager)
    handler = held._progress.get(flow_id) if held is not None else None
    step = getattr(handler, "cur_step", None) or {}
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
        found = _flow_domain(hass, manager, handler)
        domain = found[0] if found else None
    key = {"translation_key": issue.translation_key if issue else None}
    # Read before the await: another command can move the flow on meanwhile.
    filled = _placeholders(hass, manager, flow_id, issue)
    strings = await _flow_strings(hass, manager, {"handler": handler}, key)
    if strings is None or domain is None:
        return
    trans, base, _ = strings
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
    reply: dict[str, Any] = {"supported": True, "ok": True, "step": step}
    held = _open_flow(hass, flow_id, managers)
    if held is not None:
        manager, record = held
        reply["flow"] = {"manager": manager, **record}
        if step.get("type") in _OPEN_STEP_TYPES and flow_id is not None:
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


async def _entry_after(entry: ConfigEntry, modified_before: Any) -> dict[str, Any]:
    """The entry once the reload Core started for it has finished (Core holds
    the entry's setup lock while it reloads), and whether the flow changed it."""
    reply: dict[str, Any] = {"entry_id": entry.entry_id}
    try:
        async with asyncio.timeout(RELOAD_WAIT_S), entry.setup_lock:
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
    # Core's private id resolvers, imported before anything is written, so a
    # Core that moved them fails the call before it changes anything.
    from homeassistant.components.config.llm import (  # noqa: F401
        _resolve_short_entry_id,
        _resolve_short_flow_id,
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
        tool, args = _continue_call(hass, msg, held)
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
    ok, answer = await _call_core(hass, msg["ha_mcp_context"], tool, args)
    if not ok:
        return {"ok": False, "error": answer, **_record_reply(hass, flow_id, managers)}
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
    if entry is not None and "flow" not in reply:
        reply["entry"] = await _entry_after(entry, modified_before)
    if answer.get("type") == "create_entry" and parent is not None:
        # Core's answer does not name the subentry it added.
        added = _subentry_ids(hass, parent) - before
        if len(added) == 1:
            reply["subentry_id"] = added.pop()
    return reply


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers."""

    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        return {"result": await async_flow_step(hass, msg)}

    def do_flow_step(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {
                vol.Required("type"): WS_FLOW_STEP,
                vol.Required("action"): vol.In(
                    ("start", "continue", "abort", "record")
                ),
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
            do_flow_step,
            prep,
        )
    ]
