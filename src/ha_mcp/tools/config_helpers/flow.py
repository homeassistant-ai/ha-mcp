"""Config-entry-flow helpers and config subentries for ha_config_set_helper.

Each call answers one step of Home Assistant's flow, as the HA UI does
(``integration_flow_steps``); the registry settings are applied once the flow
has created or updated the helper.
"""

import asyncio
from typing import Any, NoReturn

from ...errors import ErrorCode, create_error_response
from ..coercion import parse_json_param, parse_string_list_param
from ..helpers import raise_tool_error, validate_identifier_not_empty
from ..integration_entry_settings import rename_config_subentry
from ..integration_flow_steps import (
    FlowOutcome,
    FlowTarget,
    abort_flow,
    advance_flow,
    options_target,
    step_response,
    subentry_target,
    unsent_answers_warning,
)
from .listing import raise_yaml_helper, yaml_helper
from .registry import (
    NameCheck,
    _apply_registry_updates_to_entity,
    _check_name_collision,
    _get_entities_for_config_entry,
    validate_registry_ids,
)
from .schemas import _attach_helper_skill, _helper_response


def _flow_answers(
    config: str | dict[str, Any] | list[Any] | None, **context: Any
) -> dict[str, Any] | list[dict[str, Any]] | None:
    """The call's answers: ``config`` as an object (the form the flow is at)
    or a list of objects (that form and the ones after it). ``None`` answers
    no form."""
    parsed: Any = None if config == "" else config
    if isinstance(parsed, str):
        try:
            parsed = parse_json_param(parsed, "config")
        except ValueError as err:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    str(err),
                    context={**context, "parameter": "config"},
                )
            )
    if parsed is None:
        return None
    if isinstance(parsed, list) and all(isinstance(item, dict) for item in parsed):
        return [dict(item) for item in parsed]
    if not isinstance(parsed, dict):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "config must be an object, or a list of objects (one per "
                f"form, in order), got {type(parsed).__name__}",
                context={**context, "parameter": "config"},
            )
        )
    return dict(parsed)


def _append_unsent(response: dict[str, Any], unsent: int) -> None:
    if unsent:
        response.setdefault("warnings", []).append(unsent_answers_warning(unsent))


async def _wait_for_flow_entities(
    client: Any,
    entry_id: str | None,
    action: str,
    wait: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Resolve entities for a config entry; poll briefly on create+wait.

    Graduated polling: short intervals for the first retries catch local/small
    instances quickly; steady 500ms matches typical entity_registry/list
    latency on larger remote setups without missing entities near the deadline.
    Silent retries — a transient WS failure on attempt #1 often recovers by
    the deadline, and 14 identical warnings would just flood the response.
    """
    warnings: list[str] = []
    entities: list[dict[str, Any]] = []
    if not entry_id:
        return entities, warnings
    if action == "create" and wait:
        deadline, elapsed, attempt = 5.0, 0.0, 0
        intervals = [0.2, 0.3]
        steady_interval = 0.5
        poll_warnings: list[str] = []
        while elapsed < deadline:
            poll_warnings = []
            entities = await _get_entities_for_config_entry(
                client, entry_id, poll_warnings
            )
            if entities:
                break
            step = intervals[attempt] if attempt < len(intervals) else steady_interval
            await asyncio.sleep(step)
            elapsed += step
            attempt += 1
        if not entities and poll_warnings:
            warnings.extend(poll_warnings)
    else:
        entities = await _get_entities_for_config_entry(client, entry_id, warnings)
    return entities, warnings


async def _apply_flow_registry_updates(
    client: Any,
    entity_ids: list[str],
    area_id: str | None,
    labels_list: list[str] | None,
    category: str | None,
    icon: str | None,
    extras: dict[str, Any],
    warnings: list[str],
) -> None:
    """Apply area/labels/category/icon to every entity from a flow helper, in parallel."""
    if area_id is None and labels_list is None and category is None and icon is None:
        return
    if not entity_ids:
        warnings.append(
            "area_id, labels, category and icon were not applied: Home "
            "Assistant listed no entity for this helper yet. Set them with "
            "ha_set_entity once its entity exists."
        )
        return
    applied_per_entity = list(
        await asyncio.gather(
            *(
                _apply_registry_updates_to_entity(
                    client, eid, area_id, labels_list, category, icon, warnings
                )
                for eid in entity_ids
            )
        )
    )
    # Echo a top-level convenience key only when it was actually applied to at
    # least one entity. The per-entity ``applied`` dicts are the source of
    # truth — a failed entity_registry/update leaves its key out and records a
    # warning instead — so echoing straight from the inputs would assert
    # success that the accompanying warnings contradict.
    applied_keys = {k for entry in applied_per_entity for k in entry}
    if area_id is not None and "area_id" in applied_keys:
        extras["area_id"] = area_id if area_id else None
    if labels_list is not None and "labels" in applied_keys:
        extras["labels"] = labels_list
    if category and "category" in applied_keys:
        extras["category"] = category
    if icon is not None and "icon" in applied_keys:
        extras["icon"] = icon if icon else None
    extras["applied"] = applied_per_entity


def _refuse_abort_without_flow_id(**context: Any) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            "abort=True needs the flow_id to end",
            context=context,
            suggestions=["Pass the flow_id a previous call returned"],
        )
    )


def _with_new_flows(response: dict[str, Any], outcome: FlowOutcome) -> None:
    """The flows Core opened as a follow-up during the call, as Core records them."""
    if outcome.new_flows:
        response["new_flows"] = outcome.new_flows


def _labels_list(labels: str | list[str] | None, helper_type: str) -> list[str] | None:
    try:
        parsed = parse_string_list_param(labels, "labels")
    except ValueError as e:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"Invalid labels parameter: {e}",
                context={"helper_type": helper_type},
            )
        )
    return parsed


async def _create_name_check(
    client: Any,
    helper_type: str,
    answers: dict[str, Any] | list[dict[str, Any]] | None,
    name: str | None,
) -> NameCheck:
    """The duplicate lookup for the name this call gives the new helper: a
    form answer's ``name``, else the top-level one."""
    named_answer = next(
        (
            answer
            for answer in ([answers] if isinstance(answers, dict) else answers or [])
            if "name" in answer
        ),
        {},
    )
    new_name = named_answer.get("name", name)
    return await _check_name_collision(
        client, helper_type, new_name if isinstance(new_name, str) else None
    )


async def _flow_helper_saved(
    client: Any,
    target: FlowTarget,
    outcome: FlowOutcome,
    *,
    helper_type: str,
    action: str,
    wait: bool,
    registry: tuple[str | None, list[str] | None, str | None, str | None],
    warnings: list[str],
) -> dict[str, Any]:
    """The response once Core's flow created or updated the helper, after
    the registry settings went to every entity of its config entry."""
    saved_id = outcome.entry_id if action == "create" else target.entry_id
    # An options flow's result carries no title; the entry's own stands.
    title = outcome.step.get("title") or target.title
    entities, entity_warnings = await _wait_for_flow_entities(
        client, saved_id, action, wait
    )
    warnings = [*outcome.warnings, *entity_warnings, *warnings]
    entity_ids = [e["entity_id"] for e in entities if e.get("entity_id")]
    extras: dict[str, Any] = {
        "method": "config_flow",
        "entry_id": saved_id,
        "title": title,
        "entity_ids": entity_ids,
    }
    if action == "update":
        extras["updated"] = True
    _with_new_flows(extras, outcome)
    await _apply_flow_registry_updates(client, entity_ids, *registry, extras, warnings)
    response = _helper_response(
        action,
        helper_type,
        data={"entry_id": saved_id, "title": title},
        message=f"{helper_type} helper {action}d successfully",
        warnings=warnings,
        step=outcome.step,
        **extras,
    )
    _append_unsent(response, outcome.unsent)
    return response


async def _handle_flow_helper(
    client: Any,
    helper_type: str,
    name: str | None,
    helper_id: str | None,
    config: str | dict[str, Any] | list[Any] | None,
    area_id: str | None,
    labels: str | list[str] | None,
    category: str | None,
    wait: bool,
    icon: str | None = None,
    *,
    action: str,
    MandatoryBPS: bool = False,
    flow_id: str | None = None,
    menu_choice: str | None = None,
    abort: bool = False,
) -> dict[str, Any]:
    """One step of a flow helper's config flow (create) or options flow
    (update). Once Home Assistant finishes the flow, area_id / labels /
    category / icon are applied to every entity of the helper's config entry
    (a utility_meter's tariff sensors and its select alike).
    """
    if action == "create":
        target = FlowTarget("config", helper_type)
    else:
        entry_id = validate_identifier_not_empty(
            helper_id, "helper_id", context={"helper_type": helper_type}
        )
        # A config entry id has no dot; an entity_id the list returned as YAML does.
        if "." in entry_id and (record := await yaml_helper(client, entry_id)):
            raise_yaml_helper(record)
        target = await options_target(client, entry_id, helper_type)
    if abort:
        if flow_id is None:
            _refuse_abort_without_flow_id(helper_type=helper_type)
        return await abort_flow(client, target, flow_id)

    answers = _flow_answers(config, helper_type=helper_type)
    # The top-level name is the new helper's: it answers a creation form's
    # name field, and is left out of a form without one (switch_as_x).
    named = action == "create" and name is not None and bool(name.strip())
    labels_list = _labels_list(labels, helper_type)
    # Looked up before the create, which would match itself.
    name_check = (
        await _create_name_check(client, helper_type, answers, name)
        if action == "create"
        else NameCheck(helper_type)
    )
    # Bug 16 (issue #1150): validate registry IDs BEFORE creating the config entry.
    await validate_registry_ids(
        client, area_id, labels_list, {"helpers": category}, fail_closed=True
    )

    outcome = await advance_flow(
        client,
        target,
        flow_id=flow_id,
        config=answers,
        menu_choice=menu_choice,
        defaults={"name": name} if named else None,
    )
    registry = (area_id, labels_list, category, icon)
    if outcome.is_open:
        response = await step_response(client, target, outcome)
        response.update(action=action, helper_type=helper_type)
        _with_new_flows(response, outcome)
        warnings = name_check.warnings(created=False)
        if given := [
            param
            for param, value in zip(
                ("area_id", "labels", "category", "icon"), registry, strict=True
            )
            if value is not None
        ]:
            warnings.append(
                f"{', '.join(given)} not applied yet: pass them again with the "
                "call that finishes the flow, which applies them to the "
                "helper's entities."
            )
        if warnings:
            response.setdefault("warnings", []).extend(warnings)
        return response

    response = await _flow_helper_saved(
        client,
        target,
        outcome,
        helper_type=helper_type,
        action=action,
        wait=wait,
        registry=registry,
        warnings=name_check.warnings(),
    )
    _attach_helper_skill(response, MandatoryBPS)
    return response


def _subentry_action(action: str | None, subentry_id: str | None) -> str:
    if action is None:
        return "update" if subentry_id else "create"
    if action == "create" and subentry_id is not None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "action='create' was passed with subentry_id. "
                "Omit subentry_id to create a new subentry.",
                context={
                    "helper_type": "config_subentry",
                    "action": action,
                    "subentry_id": subentry_id,
                },
            )
        )
    if action == "update" and subentry_id is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "action='update' requires subentry_id.",
                context={"helper_type": "config_subentry", "action": action},
            )
        )
    return action


_SUBENTRY_MESSAGES = {
    "created": "Config subentry created successfully",
    "reconfigured": "Config subentry reconfigured successfully",
    "unchanged": (
        "The reconfigure flow ended and the entry was not changed; step is how "
        "Home Assistant ended it"
    ),
    "ended": (
        "The reconfigure flow ended; step is how Home Assistant ended it. "
        "Whether it saved is read only through the ha_mcp_tools component"
    ),
}


def _subentry_operation(subentry_id: str | None, outcome: FlowOutcome) -> str:
    """Core ends a reconfigure with an abort whether or not it saved, so the
    operation follows whether the entry changed, which the component reads."""
    if not subentry_id:
        return "created"
    if outcome.entry_updated is None:
        return "ended"
    return "reconfigured" if outcome.entry_updated else "unchanged"


def _subentry_finished(
    entry_id: str, subentry_type: str, subentry_id: str | None, outcome: FlowOutcome
) -> dict[str, Any]:
    """A finished subentry flow: a create names the new subentry; a
    reconfigure, which Core ends with an abort, reports the entry's state
    after the reload Core ran when the component read it."""
    response: dict[str, Any] = {
        "success": True,
        "entry_id": entry_id,
        "subentry_type": subentry_type,
        "subentry_id": subentry_id or outcome.subentry_id,
        "operation": _subentry_operation(subentry_id, outcome),
        "step": outcome.step,
    }
    # Only the component reads them.
    if subentry_id and outcome.entry_state is not None:
        response.update(
            entry_state=outcome.entry_state, entry_updated=outcome.entry_updated
        )
        if outcome.entry_reason:
            response["entry_reason"] = outcome.entry_reason
    response["message"] = _SUBENTRY_MESSAGES[response["operation"]]
    _with_new_flows(response, outcome)
    return response


async def _handle_set_config_subentry(
    client: Any,
    action: str | None,
    entry_id: str | None,
    subentry_type: str | None,
    subentry_id: str | None,
    config: dict[str, Any] | list[Any] | str | None,
    MandatoryBPS: bool,
    *,
    flow_id: str | None = None,
    menu_choice: str | None = None,
    abort: bool = False,
    name: str | None = None,
) -> dict[str, Any]:
    """One step of a config subentry's flow: its create flow, or with
    ``subentry_id`` its reconfigure flow. ``name`` renames the subentry."""
    if name is not None:
        return await rename_config_subentry(
            client,
            entry_id,
            subentry_id,
            name,
            others={
                "action='create'": action == "create",
                "subentry_type": subentry_type,
                "config": config is not None,
                "flow_id": flow_id,
                "menu_choice": menu_choice,
                "abort": abort,
            },
        )
    action = _subentry_action(action, subentry_id)
    context = {"helper_type": "config_subentry", "action": action}
    entry_id = validate_identifier_not_empty(
        entry_id,
        "entry_id",
        suggestions=["Use ha_get_integration() to find the parent config entry ID"],
        context=context,
    )
    subentry_type = validate_identifier_not_empty(
        subentry_type,
        "subentry_type",
        suggestions=[
            (
                "Use ha_get_integration(entry_id=..., include_subentries=True) to "
                "see the entry's subentries and their types."
            ),
        ],
        context=context,
    )
    if subentry_id is not None:
        subentry_id = validate_identifier_not_empty(
            subentry_id, "subentry_id", context=context
        )
    answers = _flow_answers(config, **context)
    target = await subentry_target(client, entry_id, subentry_type, subentry_id)
    if abort:
        if flow_id is None:
            _refuse_abort_without_flow_id(**context)
        return await abort_flow(client, target, flow_id)

    outcome = await advance_flow(
        client, target, flow_id=flow_id, config=answers, menu_choice=menu_choice
    )
    if outcome.is_open:
        response = await step_response(client, target, outcome)
        response.update(
            action=action,
            helper_type="config_subentry",
            entry_id=entry_id,
            subentry_type=subentry_type,
        )
        _with_new_flows(response, outcome)
        return response

    response = _subentry_finished(entry_id, subentry_type, subentry_id, outcome)
    if outcome.warnings:
        response["warnings"] = list(outcome.warnings)
    _append_unsent(response, outcome.unsent)
    _attach_helper_skill(response, MandatoryBPS)
    return response
