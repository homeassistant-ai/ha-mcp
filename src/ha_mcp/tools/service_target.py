"""Effective service target for ``ha_call_service`` (#2632).

Core owns target validation and expansion. This module merges the target a
call names (``target``, the top-level ``entity_id`` and target fields inside
``data``) into the target block sent to ``homeassistant__call_action``, and
reads Core's own ``extract_from_target`` result for the effective entity list.

Nothing here dispatches, validates target member types, or keeps a list of
valid target members. Core's schema does that; the one list here names the
members that can resolve to entities, so policy and visibility can see what a
call can reach.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantClient,
)
from ..errors import create_entity_not_found_error, create_validation_error
from .helpers import core_error_message, raise_tool_error

logger = logging.getLogger(__name__)

# The target members Core expands from a scope to entities. ``entity_id`` is
# the direct member; its value is read with :func:`entity_id_values`.
TARGET_SCOPE_MEMBERS = ("device_id", "area_id", "floor_id", "label_id")
TARGET_ENTITY_FIELD = "entity_id"
TARGET_SELECTION_KEYS = (TARGET_ENTITY_FIELD, *TARGET_SCOPE_MEMBERS)


@dataclass(frozen=True)
class ResolvedTarget:
    """One service call's effective target, resolved by Core's own expansion.

    ``target`` is the (merged) block to send to Core; ``data`` is the service
    data without the target selection fields. ``effective`` is the entity list
    Core resolves the selection to, after the caller's ``exclude``. ``explicit``
    is true when the target names entity IDs only (no scope member, no
    template), so a missing entity can be reported before dispatch.
    """

    target: dict[str, Any] | None
    data: dict[str, Any]
    effective: tuple[str, ...] = ()
    explicit: bool = False
    warnings: tuple[str, ...] = ()


def entity_id_values(value: Any) -> list[str]:
    """The entity IDs in ``value``: a string, a CSV string, or a list of them.

    Format normalization only: a value that is not a string or a list of
    strings gives no IDs and is left for Core to refuse.
    """
    if isinstance(value, str):
        parts: list[Any] = [value]
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        return []
    ids: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        ids.extend(chunk.strip() for chunk in part.split(",") if chunk.strip())
    return ids


def has_scope_members(value: Any) -> bool:
    """Whether a target mapping carries a scope member Core expands."""
    return isinstance(value, dict) and any(
        value.get(member) for member in TARGET_SCOPE_MEMBERS
    )


def has_template(value: Any) -> bool:
    """Whether a JSON-shaped value carries a Home Assistant template."""
    if isinstance(value, str):
        return any(token in value for token in ("{{", "{%", "{#"))
    if isinstance(value, dict):
        return any(
            has_template(key) or has_template(item) for key, item in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(has_template(item) for item in value)
    return False


def target_selection_from_args(args: dict[str, Any]) -> dict[str, Any]:
    """The target selection ``ha_call_service`` arguments name, for policy.

    Reads the top-level ``entity_id``, ``target`` and the target fields inside
    ``data``. Values are returned as given; callers normalize entity IDs.
    """
    selection: dict[str, Any] = {}
    data = args.get("data")
    if isinstance(data, dict):
        for key in TARGET_SELECTION_KEYS:
            if key in data and data[key] is not None:
                selection[key] = data[key]
    target = args.get("target")
    if isinstance(target, dict):
        selection.update(target)
    entity_id = args.get("entity_id")
    if isinstance(entity_id, str) and entity_id.strip():
        selection[TARGET_ENTITY_FIELD] = entity_id
    return selection


def _fail_target(message: str, *, context: dict[str, Any] | None = None) -> None:
    raise_tool_error(
        create_validation_error(
            f"{message} Nothing was dispatched.",
            parameter="target",
            context=context,
        )
    )


async def _extract_target(
    client: HomeAssistantClient, selection: Any
) -> dict[str, Any]:
    """Core's extraction of ``selection``; refuse with Core's own error."""
    reply = await client.send_websocket_message(
        {"type": "extract_from_target", "target": selection}
    )
    if not reply.get("success"):
        message = core_error_message(reply.get("error", "Unknown error"))
        raise_tool_error(
            create_validation_error(
                f"Home Assistant refused the target: {message}. Nothing was dispatched.",
                parameter="target",
                context={"ha_error_code": reply.get("error_code")},
            )
        )
    result = reply.get("result")
    if not isinstance(result, dict):
        raise_tool_error(
            create_validation_error(
                "Home Assistant returned no target resolution. Nothing was dispatched.",
                parameter="target",
            )
        )
    return result


def _missing_entities(result: dict[str, Any]) -> dict[str, list[str]]:
    return {
        key: sorted(str(item) for item in value)
        for key, value in result.items()
        if key.startswith("missing_") and value
    }


def _apply_entity_id_override(
    merged: dict[str, Any] | None, entity_id: str
) -> tuple[dict[str, Any], str | None]:
    """Apply the top-level entity_id to ``merged``, warning on a replacement."""
    if merged is None:
        return {TARGET_ENTITY_FIELD: entity_id}, None
    previous = entity_id_values(merged.get(TARGET_ENTITY_FIELD))
    chosen = entity_id_values(entity_id)
    warning = (
        "The top-level entity_id parameter replaced target.entity_id; "
        "target.entity_id was not called."
        if previous and previous != chosen
        else None
    )
    return {**merged, TARGET_ENTITY_FIELD: entity_id}, warning


async def _selection_for_call(
    client: HomeAssistantClient,
    *,
    target: dict[str, Any] | None,
    entity_id: str | None,
    data: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    """Merge the call's target fields into Core's target block and clean data."""
    warnings: list[str] = []
    if target is not None and not isinstance(target, dict):
        await _extract_target(client, target)

    data_target = {
        key: data[key]
        for key in TARGET_SELECTION_KEYS
        if key in data and data[key] is not None
    }
    merged: dict[str, Any] | None = dict(target) if isinstance(target, dict) else None
    if entity_id is not None and entity_id.strip():
        merged, warning = _apply_entity_id_override(merged, entity_id)
        if warning:
            warnings.append(warning)

    if isinstance(target, dict) and not target and not entity_id and not data_target:
        _fail_target("target is empty: give at least one target member or omit target.")

    if merged is None:
        selection = data_target
    else:
        selection = {**data_target, **merged}
    clean_data = {
        key: value for key, value in data.items() if key not in TARGET_SELECTION_KEYS
    }
    return selection, clean_data, warnings


def _broadcast_target(selection: dict[str, Any]) -> str | None:
    """The lower-case broadcast target when selection names only all/none."""
    entity_ids = entity_id_values(selection.get(TARGET_ENTITY_FIELD))
    if (
        len(entity_ids) == 1
        and entity_ids[0].lower() in ("all", "none")
        and not has_scope_members(selection)
    ):
        return entity_ids[0].lower()
    return None


async def resolve_target(
    client: HomeAssistantClient,
    *,
    target: dict[str, Any] | None,
    entity_id: str | None,
    data: dict[str, Any],
) -> ResolvedTarget:
    """Merge and resolve one call's target through Core's own extraction."""
    selection, clean_data, warnings = await _selection_for_call(
        client, target=target, entity_id=entity_id, data=data
    )
    if not selection:
        return ResolvedTarget(target=None, data=clean_data, warnings=tuple(warnings))

    broadcast = _broadcast_target(selection)
    if broadcast is not None:
        # Core's service schema takes these broadcast targets; its extraction
        # command validates entity IDs only and has no entity list for them.
        return ResolvedTarget(
            target=selection,
            data=clean_data,
            effective=(broadcast,),
            explicit=True,
            warnings=tuple(warnings),
        )

    # Core's extraction command takes individual IDs, while its service schema
    # also takes a comma-separated entity_id string. Normalize the copy sent
    # to extraction; the dispatch target keeps what the caller named.
    entity_ids = entity_id_values(selection.get(TARGET_ENTITY_FIELD))
    extraction_selection = selection
    if TARGET_ENTITY_FIELD in selection and entity_ids:
        extraction_selection = {**selection, TARGET_ENTITY_FIELD: entity_ids}

    result = await _extract_target(client, extraction_selection)
    effective = tuple(
        sorted(str(item) for item in result.get("referenced_entities") or [])
    )
    missing = _missing_entities(result)
    if not effective:
        names = "; ".join(
            f"{key.removeprefix('missing_')} {', '.join(value)}"
            for key, value in missing.items()
        )
        _fail_target(
            "target matches no entities" + (f" ({names})" if names else "") + "."
        )
    for key, value in missing.items():
        warnings.append(
            f"Home Assistant found no {key.removeprefix('missing_')[:-1]} "
            f"{', '.join(value)}; the target's other matches were dispatched."
        )
    explicit = not has_scope_members(selection) and not has_template(selection)
    return ResolvedTarget(
        target=selection,
        data=clean_data,
        effective=effective,
        explicit=explicit,
        warnings=tuple(warnings),
    )


def filter_hidden_entities(
    resolved: ResolvedTarget, hidden: set[str]
) -> tuple[ResolvedTarget, int]:
    """Leave hidden entities out of ``resolved`` before anything dispatches.

    A scope target keeps its Core semantics and excludes the hidden entities
    through Core's own ``exclude`` member. An explicit target list drops them.
    Returns the filtered target and how many hidden entities were left out.
    """
    affected = [entity for entity in resolved.effective if entity in hidden]
    if not affected:
        return resolved, 0
    visible = tuple(entity for entity in resolved.effective if entity not in hidden)
    target = dict(resolved.target or {})
    if has_scope_members(target):
        exclude = target.get("exclude")
        exclude = dict(exclude) if isinstance(exclude, dict) else {}
        existing = entity_id_values(exclude.get(TARGET_ENTITY_FIELD))
        exclude[TARGET_ENTITY_FIELD] = sorted({*existing, *affected})
        target["exclude"] = exclude
    else:
        target[TARGET_ENTITY_FIELD] = list(visible)
    return (
        replace(resolved, target=target, effective=visible),
        len(affected),
    )


async def verify_explicit_entities(
    client: HomeAssistantClient, resolved: ResolvedTarget
) -> ResolvedTarget:
    """Check explicit entity IDs exist before dispatch, without waiting.

    Core's extraction keeps an explicit missing entity in its referenced list.
    A single explicit ID is read with the state endpoint (404 is definitive);
    a multi-ID explicit target checks the states list, refuses when none exist
    and drops the missing ones from the dispatched target with a warning.
    Other read failures are inconclusive and leave dispatch unchanged.
    """
    if not resolved.explicit or not resolved.effective:
        return resolved
    from .util_helpers import is_single_entity_target

    real = [entity for entity in resolved.effective if is_single_entity_target(entity)]
    if not real:
        return resolved
    if len(resolved.effective) == 1:
        entity = real[0]
        try:
            await client.get_entity_state(entity)
        except HomeAssistantAPIError as err:
            if err.status_code == 404:
                raise_tool_error(create_entity_not_found_error(entity))
        except Exception as err:  # noqa: BLE001 - an inconclusive read does not refuse
            logger.debug("Could not check explicit target %s: %s", entity, err)
        return resolved
    try:
        states = await client.get_states()
    except Exception as err:  # noqa: BLE001 - an inconclusive read does not refuse
        logger.debug("Could not check explicit targets: %s", err)
        return resolved
    existing = {
        state["entity_id"]
        for state in states
        if isinstance(state, dict) and isinstance(state.get("entity_id"), str)
    }
    missing = [entity for entity in real if entity not in existing]
    if not missing:
        return resolved
    remaining = tuple(entity for entity in resolved.effective if entity not in missing)
    if not remaining:
        _fail_target(f"target matches no entities (missing {', '.join(missing)}).")
    target = dict(resolved.target or {})
    target[TARGET_ENTITY_FIELD] = list(remaining)
    warning = (
        f"Home Assistant found no entities {', '.join(missing)}; "
        "the target's other matches were dispatched."
    )
    return replace(
        resolved,
        target=target,
        effective=remaining,
        warnings=(*resolved.warnings, warning),
    )
