"""The ``operations`` batch of ``ha_call_service`` (#2632).

One call that carries several service calls: each row uses the single-call
vocabulary (``domain``, ``service``, plus ``entity_id``, ``target`` and
``data``), validates on its own, and dispatches through the component's
``ha_mcp_tools/call_action`` command. Core validates and expands each row's
target; a row that fails validation is reported in ``skipped_details`` beside
the rows that ran. A batch that targets a group together with one of its own
members is refused before anything dispatches.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, NamedTuple, NotRequired, TypedDict

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

from ha_mcp._vendor.fastmcp import Context
from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantClient
from ..errors import ErrorCode, create_error_response, create_validation_error
from ..utils.entity_membership import normalize_member_entity_ids
from .coercion import JSON_STRING_COERCION, parse_json_param
from .helpers import (
    exception_to_structured_error,
    format_member_list,
    raise_tool_error,
    safe_progress,
)
from .service_target import (
    ResolvedTarget,
    filter_hidden_entities,
    resolve_target,
    verify_explicit_entities,
)

logger = logging.getLogger(__name__)

_ROW_KEYS = frozenset({"domain", "service", "entity_id", "target", "data"})
_ROW_SHAPE_SUGGESTION = (
    "Each operation is a service call: domain, service, and optionally "
    "entity_id, target or data"
)


class BulkControlOperation(TypedDict):
    """One row of a ``ha_call_service`` ``operations`` batch."""

    domain: Annotated[
        str,
        Field(
            min_length=1,
            description="Service domain, e.g. 'light' or 'lock'.",
        ),
    ]
    service: Annotated[
        str,
        Field(
            min_length=1,
            description="Service name in the domain, e.g. 'turn_on' or 'unlock'.",
        ),
    ]
    entity_id: NotRequired[
        Annotated[
            str,
            Field(
                min_length=1,
                description=(
                    "Entity ID(s) the row targets, one ID or comma-separated. "
                    "Wins over target.entity_id."
                ),
            ),
        ]
    ]
    target: NotRequired[
        Annotated[
            dict[str, Any],
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Home Assistant target block: entity_id, device_id, area_id, "
                    "floor_id, label_id, and exclude. Core expands and validates it."
                )
            ),
        ]
    ]
    data: NotRequired[
        Annotated[
            dict[str, Any],
            JSON_STRING_COERCION,
            Field(description="Optional service-call data for this row."),
        ]
    ]


BulkControlOperation.__pydantic_config__ = ConfigDict(extra="forbid")  # type: ignore[attr-defined]
_BULK_CONTROL_OPERATION_ADAPTER = TypeAdapter(BulkControlOperation)


def _skip(
    skipped: list[dict[str, Any]],
    index: int,
    operation: Any,
    code: ErrorCode,
    message: str,
    *,
    suggestions: list[str] | None = None,
) -> None:
    entry = create_error_response(
        code,
        message,
        suggestions=suggestions,
        context={"index": index},
    )
    entry["operation"] = operation
    skipped.append(entry)


def _tool_error_body(exc: ToolError) -> dict[str, Any]:
    """The structured response a ToolError carries, or a fallback shape."""
    try:
        body = json.loads(str(exc))
    except ValueError:
        body = None
    if isinstance(body, dict):
        return body
    entry = create_error_response(
        ErrorCode.VALIDATION_INVALID_PARAMETER, str(exc) or "Operation failed"
    )
    return entry


def _parse_bulk_operations(operations: Any) -> list[Any]:
    """Parse the batch JSON while preserving each row's runtime failure."""
    try:
        parsed = parse_json_param(operations, "operations")
    except ValueError as exc:
        raise_tool_error(
            create_validation_error(
                f"Invalid operations parameter: {exc}",
                parameter="operations",
                invalid_json=True,
            )
        )
    if not isinstance(parsed, list):
        raise_tool_error(
            create_validation_error(
                "Operations parameter must be a list",
                parameter="operations",
                details=f"Received type: {type(parsed).__name__}",
            )
        )
    return parsed


def _validate_row(
    index: int,
    operation: Any,
    skipped: list[dict[str, Any]],
    validate_service: Callable[[str, str], Any] | None,
) -> BulkControlOperation | None:
    """Validate one row on its own; record a skip entry and return None if bad."""
    if not isinstance(operation, dict):
        _skip(
            skipped,
            index,
            operation,
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Operation at index {index} is not a dict: {type(operation).__name__}",
        )
        return None
    unknown_keys = sorted(str(key) for key in set(operation) - _ROW_KEYS)
    if unknown_keys:
        _skip(
            skipped,
            index,
            operation,
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Operation at index {index} contains unsupported key(s): "
            f"{', '.join(unknown_keys)}",
            suggestions=[_ROW_SHAPE_SUGGESTION],
        )
        return None
    missing = [
        field
        for field in ("domain", "service")
        if not isinstance(operation.get(field), str) or not operation[field].strip()
    ]
    if missing:
        _skip(
            skipped,
            index,
            operation,
            ErrorCode.VALIDATION_MISSING_PARAMETER,
            f"Operation at index {index} missing required fields: {', '.join(missing)}",
            suggestions=[_ROW_SHAPE_SUGGESTION],
        )
        return None
    try:
        row = _BULK_CONTROL_OPERATION_ADAPTER.validate_python(operation)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False)[0]
        location = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg", "invalid value"))
        _skip(
            skipped,
            index,
            operation,
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"Operation at index {index} failed validation"
            + (f" for {location}" if location else "")
            + f": {message}",
            suggestions=[_ROW_SHAPE_SUGGESTION],
        )
        return None
    if validate_service is not None:
        try:
            validate_service(row["domain"], row["service"])
        except ToolError as exc:
            entry = _tool_error_body(exc)
            entry["index"] = index
            entry["operation"] = operation
            skipped.append(entry)
            return None
    return row


def _expand_membership_transitively(
    entity_id: str, states_by_id: dict[str, Any], *, visited: set[str] | None = None
) -> set[str]:
    """Every entity reachable from ``entity_id`` via group/aggregate membership."""
    if visited is None:
        visited = set()
    if entity_id in visited:
        return set()
    visited.add(entity_id)
    state = states_by_id.get(entity_id)
    if state is None:
        return set()
    members = normalize_member_entity_ids(state.get("attributes"))
    if not members:
        return set()
    expanded = set(members)
    for member_id in members:
        expanded.update(
            _expand_membership_transitively(member_id, states_by_id, visited=visited)
        )
    return expanded


class _GroupConflict(NamedTuple):
    """One group/aggregate entity's conflict with an operations batch."""

    unlisted_members: list[str]
    redundant_members: list[str]


def _find_group_member_conflicts(
    entity_ids: set[str], states: list[Any]
) -> dict[str, _GroupConflict]:
    """Return ``{group_entity_id: _GroupConflict}`` for group/member overlaps."""
    states_by_id = {
        state["entity_id"]: state
        for state in states
        if isinstance(state, dict) and isinstance(state.get("entity_id"), str)
    }
    conflicts: dict[str, _GroupConflict] = {}
    for entity_id in sorted(entity_ids):
        transitive_members = _expand_membership_transitively(entity_id, states_by_id)
        if not transitive_members:
            continue
        redundant_members = sorted((entity_ids & transitive_members) - {entity_id})
        if not redundant_members:
            continue
        unlisted_members = sorted(transitive_members - entity_ids)
        conflicts[entity_id] = _GroupConflict(unlisted_members, redundant_members)
    return conflicts


async def _reject_group_member_conflicts(
    client: HomeAssistantClient, entity_ids: set[str]
) -> None:
    """Fail closed when a batch targets a group with one of its own members."""
    if len(entity_ids) < 2:
        return
    try:
        states = await client.get_states()
    except ToolError:
        raise
    except Exception as exc:
        exception_to_structured_error(
            exc,
            context={"operation": "bulk operations group-safety check"},
            suggestions=[
                "Could not verify this operations batch against group/"
                + "aggregate membership, so nothing was dispatched.",
                "Retry the request; this may be a transient Home Assistant "
                + "connectivity issue.",
            ],
        )
        raise  # unreachable: exception_to_structured_error always raises
    conflicts = _find_group_member_conflicts(entity_ids, states)
    if not conflicts:
        return
    detail = "; ".join(
        (
            f"'{group}' will also affect {format_member_list(conflict.unlisted_members)}, "
            "which this batch did not list"
            if conflict.unlisted_members
            else f"'{group}' is redundant with its own already-listed "
            f"member(s) {format_member_list(conflict.redundant_members)}"
        )
        for group, conflict in sorted(conflicts.items())
    )
    raise_tool_error(
        create_validation_error(
            "This operations batch targets a group/aggregate entity "
            f"together with one or more of its own individual members: {detail}. "
            "Home Assistant applies the action to every member when the "
            "group entity is targeted, regardless of what else is listed "
            "separately -- a member row does not protect or exempt it from "
            "the group's own action. Target ONLY the group, or ONLY the "
            "specific member(s) you want affected, never both in the same "
            "call. To affect only the intended members, build one operations "
            "row for each intended member and omit the group row.",
            parameter="operations",
        )
    )


def _service_param_beside_operations_offender(
    *,
    domain: str | None,
    service: str | None,
    entity_id: str | None,
    target: dict[str, Any] | None,
    data: dict[str, Any] | None,
    ws_command: str | None,
    return_response: bool,
    verbose: bool,
    result_fields: Any,
    result_attribute_keys: Any,
    wait: bool,
) -> str | None:
    """Name the one service-call parameter set beside an ``operations`` batch."""
    for name, value in (
        ("domain", domain),
        ("service", service),
        ("entity_id", entity_id),
        ("target", target),
        ("data", data),
        ("ws_command", ws_command),
    ):
        if value is not None:
            return name
    if return_response:
        return "return_response"
    if verbose:
        return "verbose"
    if result_fields is not None:
        return "result_fields"
    if result_attribute_keys is not None:
        return "result_attribute_keys"
    if wait is False:
        return "wait"
    return None


def reject_service_params_beside_operations(
    *,
    domain: str | None,
    service: str | None,
    entity_id: str | None,
    target: dict[str, Any] | None,
    data: dict[str, Any] | None,
    ws_command: str | None,
    return_response: bool,
    verbose: bool,
    result_fields: Any,
    result_attribute_keys: Any,
    wait: bool = True,
) -> None:
    """Refuse a single-call parameter on a call that carries ``operations``."""
    offender = _service_param_beside_operations_offender(
        domain=domain,
        service=service,
        entity_id=entity_id,
        target=target,
        data=data,
        ws_command=ws_command,
        return_response=return_response,
        verbose=verbose,
        result_fields=result_fields,
        result_attribute_keys=result_attribute_keys,
        wait=wait,
    )
    if offender is None:
        return
    raise_tool_error(
        create_validation_error(
            f"'{offender}' is a service-call parameter and cannot be used "
            "with 'operations'. Send either one service call (domain and "
            "service) or an operations batch with no service-call "
            "parameters: each row carries its own domain, service, entity_id, "
            "target and data.",
            parameter=offender,
        )
    )


def _validated_rows(
    parsed_operations: list[Any],
    skipped: list[dict[str, Any]],
    validate_service: Callable[[str, str], Any] | None,
) -> list[tuple[int, BulkControlOperation]]:
    rows: list[tuple[int, BulkControlOperation]] = []
    for index, operation in enumerate(parsed_operations):
        row = _validate_row(index, operation, skipped, validate_service)
        if row is not None:
            rows.append((index, row))
    return rows


def _all_failed(parsed_count: int, skipped: list[dict[str, Any]]) -> None:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"All {parsed_count} operation(s) failed validation; "
            "nothing was dispatched",
            suggestions=[
                _ROW_SHAPE_SUGGESTION,
                "Each operation requires 'domain' and 'service'",
                "Check skipped_details for the per-operation reason",
                "Example: {'domain': 'light', 'service': 'turn_on', "
                + "'entity_id': 'light.living_room'}",
            ],
            context={"skipped_details": skipped},
        )
    )


async def _resolve_eligible_rows(
    client: HomeAssistantClient,
    rows: list[tuple[int, BulkControlOperation]],
    *,
    hidden: set[str],
    skipped: list[dict[str, Any]],
    hidden_warnings: list[str],
) -> list[tuple[int, BulkControlOperation, ResolvedTarget, list[str]]]:
    eligible: list[tuple[int, BulkControlOperation, ResolvedTarget, list[str]]] = []
    for index, row in rows:
        try:
            resolved = await resolve_target(
                client,
                target=row.get("target"),
                entity_id=row.get("entity_id"),
                data=row.get("data") or {},
            )
            resolved, hidden_count = filter_hidden_entities(resolved, hidden)
            warnings = list(resolved.warnings)
            if hidden_count:
                warning = (
                    f"The visibility filter hid {hidden_count} target "
                    f"entit{'y' if hidden_count == 1 else 'ies'}; "
                    "they were not called."
                )
                hidden_warnings.append(warning)
                warnings.append(warning)
            if hidden_count and not resolved.effective:
                raise_tool_error(
                    create_validation_error(
                        "target matches no visible entities; nothing was dispatched.",
                        parameter="operations",
                    )
                )
            resolved = await verify_explicit_entities(client, resolved)
        except ToolError as exc:
            entry = _tool_error_body(exc)
            entry["index"] = index
            entry["operation"] = row
            skipped.append(entry)
            continue
        eligible.append((index, row, resolved, warnings))
    return eligible


def _batch_response(
    parsed_count: int,
    results: list[dict[str, Any]],
    skipped: list[dict[str, Any]],
    parallel: bool,
    extra_warnings: list[str] | None = None,
) -> dict[str, Any]:
    successful = sum(1 for item in results if item.get("success") is True)
    failed = len(results) - successful + len(skipped)
    warnings_all = list(
        dict.fromkeys(
            [
                warning
                for item in results
                for warning in (item.get("warnings") or [])
                if isinstance(warning, str)
            ]
            + list(extra_warnings or [])
        )
    )
    response: dict[str, Any] = {
        "success": successful > 0,
        "total_operations": parsed_count,
        "successful_commands": successful,
        "failed_commands": failed,
        "skipped_operations": len(skipped),
        "execution_mode": "parallel" if parallel else "sequential",
        "operation_ids": [],
        "results": results,
        "follow_up": None,
    }
    if skipped:
        response["skipped_details"] = skipped
        response["suggestions"] = [
            _ROW_SHAPE_SUGGESTION,
            "Some operations were skipped due to validation errors",
            "Each operation requires 'domain' and 'service' fields",
            "Check skipped_details for specific errors",
            "Example format: {'domain': 'light', 'service': 'turn_on', "
            + "'entity_id': 'light.living_room'}",
        ]
    if warnings_all:
        response["warnings"] = warnings_all
    return response


async def _run_rows(
    eligible: list[tuple[int, BulkControlOperation, ResolvedTarget, list[str]]],
    dispatch_row: Callable[
        [int, BulkControlOperation, ResolvedTarget, list[str]],
        Awaitable[dict[str, Any]],
    ],
    *,
    parallel: bool,
    ctx: Context | None,
) -> list[dict[str, Any]]:
    async def _run(
        item: tuple[int, BulkControlOperation, ResolvedTarget, list[str]],
    ) -> dict[str, Any]:
        index, row, resolved, warnings = item
        try:
            return await dispatch_row(index, row, resolved, warnings)
        except ToolError as exc:
            entry = _tool_error_body(exc)
            entry.update(
                {
                    "index": index,
                    "domain": row["domain"],
                    "service": row["service"],
                    "command_sent": False,
                }
            )
            return entry

    if parallel:
        results = list(await asyncio.gather(*(_run(item) for item in eligible)))
    else:
        results = []
        total = len(eligible)
        for position, item in enumerate(eligible, 1):
            results.append(await _run(item))
            row = item[1]
            target = row.get("entity_id") or row["domain"]
            await safe_progress(
                ctx,
                progress=position,
                total=total,
                message=f"{target} {row['service']} dispatched",
            )
    results.sort(key=lambda item: item.get("index", 0))
    return results


async def dispatch_operations(
    client: HomeAssistantClient,
    operations: Any,
    *,
    parallel: bool,
    ctx: Context | None,
    validate_service: Callable[[str, str], Any] | None,
    dispatch_row: Callable[
        [int, BulkControlOperation, ResolvedTarget, list[str]],
        Awaitable[dict[str, Any]],
    ],
    hidden_loader: Callable[[], Awaitable[set[str]]] | None,
) -> dict[str, Any]:
    """Validate one operations batch, guard group conflicts, dispatch each row.

    Each eligible row resolves its target with Core's extraction and visibility
    filtering before anything dispatches; rows that fail pre-dispatch checks
    are reported in ``skipped_details``. The remaining rows go through
    ``dispatch_row`` (the component ``call_action`` route).
    """
    parsed_operations = _parse_bulk_operations(operations)
    if not parsed_operations:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_MISSING_PARAMETER,
                "No operations provided",
                suggestions=["Provide a list of device control operations"],
                context={"results": []},
            )
        )
    skipped: list[dict[str, Any]] = []
    rows = _validated_rows(parsed_operations, skipped, validate_service)
    if not rows:
        _all_failed(len(parsed_operations), skipped)
    hidden = await hidden_loader() if hidden_loader is not None else set()
    hidden_warnings: list[str] = []
    eligible = await _resolve_eligible_rows(
        client, rows, hidden=hidden, skipped=skipped, hidden_warnings=hidden_warnings
    )
    if not eligible:
        _all_failed(len(parsed_operations), skipped)
    entity_ids = {
        entity
        for _index, _row, resolved, _warnings in eligible
        for entity in resolved.effective
    }
    await _reject_group_member_conflicts(client, entity_ids)
    total = len(eligible)
    await safe_progress(ctx, progress=0, total=total, message="dispatching operations")
    results = await _run_rows(eligible, dispatch_row, parallel=parallel, ctx=ctx)
    await safe_progress(
        ctx,
        progress=total,
        total=total,
        message=f"dispatched {total} op(s); each op's result shows its outcome",
    )
    return _batch_response(
        len(parsed_operations),
        results,
        skipped,
        parallel,
        extra_warnings=hidden_warnings,
    )
