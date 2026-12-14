"""The ``operations`` batch of ``ha_call_service`` (#2632).

One call that carries several entity actions: the rows are validated once, a
batch that targets a group or aggregate together with one of its own members is
refused before anything is dispatched, and the dispatch goes through the
component's ``ha_mcp_tools/bulk_call_service`` frame when the component
advertises it, else through one legacy service call per row.
"""

import logging
from typing import Annotated, Any, NamedTuple, NotRequired, TypedDict, cast

from pydantic import ConfigDict, Field, TypeAdapter, ValidationError

from ha_mcp._vendor.fastmcp import Context
from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantClient
from ..errors import create_validation_error
from ..utils.entity_membership import normalize_member_entity_ids
from .coercion import JSON_STRING_COERCION, parse_json_param
from .helpers import (
    exception_to_structured_error,
    format_member_list,
    raise_tool_error,
)

logger = logging.getLogger(__name__)

# HA's native scene platform sets its ``entity_id`` attribute to the entities
# the scene CONFIGURES (homeassistant/components/homeassistant/scene.py:
# ``{ATTR_ENTITY_ID: list(self.scene_config.states)}``), not entities it is
# structurally composed of. A scene assigned to a selected area must never be
# admitted as an expansion root here.
_NON_AGGREGATE_ROOT_DOMAINS = frozenset({"scene"})


class BulkControlOperation(TypedDict):
    """One row of a ``ha_call_service`` ``operations`` batch."""

    entity_id: Annotated[
        str,
        Field(
            min_length=1,
            description="Exact Home Assistant entity ID, e.g. 'light.kitchen'.",
        ),
    ]
    action: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Device action such as 'on', 'off', or 'toggle'. For lights, use "
                "'off' instead of the ha_call_service form 'turn_off'."
            ),
        ),
    ]
    parameters: NotRequired[
        Annotated[
            dict[str, Any],
            JSON_STRING_COERCION,
            Field(
                description=(
                    "Optional action parameters, e.g. {'brightness_pct': 30} "
                    "when action='on'. Each domain has a fixed allowlist of "
                    "supported keys; keys outside it are ignored rather than "
                    "rejected. Use ha_call_service for parameters this tool "
                    "does not carry."
                )
            ),
        ]
    ]
    timeout_seconds: NotRequired[
        Annotated[
            float,
            Field(
                ge=0,
                allow_inf_nan=False,
                # ``strict`` for the same reason validate_first carries it:
                # lax mode coerces ``true`` to 1.0, so a bool would land
                # downstream as a silent one-second timeout.
                strict=True,
                description=(
                    "Optional confirmation timeout. On the component path, all "
                    "operations share the maximum requested wait (default 10s, "
                    "capped at 60s); 0 disables confirmation waiting."
                ),
            ),
        ]
    ]
    validate_first: NotRequired[
        Annotated[
            bool,
            Field(
                strict=True,
                description=(
                    "Report an ENTITY_NOT_FOUND failure when the target entity "
                    "does not exist; default true. On the component batch path "
                    "this is detected from the captured pre-state rather than by "
                    "preventing dispatch. The action is always validated."
                ),
            ),
        ]
    ]


# Pydantic reads this runtime config when generating the TypedDict schema. Keep it
# outside the class body because mypy permits only field declarations there.
BulkControlOperation.__pydantic_config__ = ConfigDict(extra="forbid")  # type: ignore[attr-defined]
_BULK_CONTROL_OPERATION_ADAPTER = TypeAdapter(BulkControlOperation)


def _parse_bulk_operations(operations: Any) -> list[Any]:
    """Parse explicit bulk rows while preserving per-row runtime failures."""
    try:
        parsed_operations = parse_json_param(operations, "operations")
    except ValueError as exc:
        raise_tool_error(
            create_validation_error(
                f"Invalid operations parameter: {exc}",
                parameter="operations",
                invalid_json=True,
            )
        )
    if not isinstance(parsed_operations, list):
        raise_tool_error(
            create_validation_error(
                "Operations parameter must be a list",
                parameter="operations",
                details=f"Received type: {type(parsed_operations).__name__}",
            )
        )
    operations_list: list[Any] = []
    for index, operation in enumerate(parsed_operations):
        try:
            operations_list.append(
                _BULK_CONTROL_OPERATION_ADAPTER.validate_python(operation)
            )
        except ValidationError as exc:
            # include_input=False: a malformed row can carry a lock or alarm
            # code in its `parameters`, and str(exc) would otherwise write
            # that value to persistent logs.
            logger.warning(
                "operations row %d failed schema validation: %s",
                index,
                exc.errors(include_url=False, include_input=False),
            )
            # The malformed row is deliberately preserved (not dropped) so
            # the runtime batch validator downstream still reports it as a
            # per-operation failure with its own diagnostics, instead of it
            # silently vanishing from the batch.
            operations_list.append(operation)
    return operations_list


def _expand_membership_transitively(
    entity_id: str, states_by_id: dict[str, Any], *, visited: set[str] | None = None
) -> set[str]:
    """Return every entity reachable from ``entity_id`` via nested
    group/aggregate membership -- direct members and, recursively, THEIR
    members too (an outer Zone containing an inner Room group, say).

    ``visited`` guards against a membership cycle; an entity already seen
    on this walk is treated as having no further members instead of
    recursing forever. Keyword-only and defaulted to ``None`` (allocated
    internally on first call) rather than a plain mutable positional
    parameter: today every top-level caller happens to pass a fresh
    ``set()``, but a positional mutable default is the kind of thing a
    later "optimization" hoists out of a loop -- which would silently
    start returning empty member sets (everything already "visited") and
    lose conflicts instead of erroring. Best-effort, not authoritative: an
    unknown or stateless entity simply contributes no members, mirroring
    ``_find_group_member_conflicts``'s own tolerance for a batch that
    references something ``states`` doesn't have -- this is a safety-net
    scan over the small set of entities in one batch, not graph-integrity
    validation of a resolved dispatch set, which is right to raise on those
    cases.
    """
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
    """One group/aggregate entity's conflict with an operations batch.

    ``unlisted_members``: this group's members that were NOT separately
    listed in the batch -- the entities the group's own cascade will
    change WITHOUT the caller having asked for them. This is the
    actionable half of the report: the caller needs to know which
    entities their attempt to exclude something actually failed to
    protect. Preferred over ``redundant_members`` whenever non-empty.
    ``redundant_members``: this group's members that WERE also listed
    separately -- harmless (each ends up in the requested state either
    way via the group's own fan-out), but still flagged as a conflict
    since a differing per-row action or parameters races that fan-out
    rather than safely overriding it. Reported only when
    ``unlisted_members`` is empty (every member is already accounted
    for), since naming the harmless rows instead of the harmed ones is
    the wrong report even when both are non-empty.
    """

    unlisted_members: list[str]
    redundant_members: list[str]


def _find_group_member_conflicts(
    entity_ids: set[str], states: list[Any]
) -> dict[str, _GroupConflict]:
    """Return ``{group_entity_id: _GroupConflict}`` for every group/
    aggregate entity this batch targets alongside one or more of its own
    members -- direct or nested (a batch targeting an outer group and a
    leaf reachable only through an inner group it contains is exactly as
    unsafe as targeting the inner group and that leaf directly).

    Scenes ARE checked here, unlike ``_NON_AGGREGATE_ROOT_DOMAINS``, which
    keeps a scene out of an expansion root: the two ask different questions.
    Expanding an entity's ``entity_id`` attribute asks "may I include" -- no
    for a scene, since its configured targets can live anywhere in the house
    and would wrongly be dragged into a scope. This function asks "will
    dispatching this row also change something else named in this same
    batch" -- yes for a scene: ``scene.turn_on`` applies the scene's stored
    states to every entity it configures, exactly the same batch-internal
    race a real group's cascade creates. Skipping scenes here would leave
    that race open for the one entity type whose whole purpose is fanning
    a single action out to many others.
    """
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


async def _reject_operations_group_member_conflicts(
    client: HomeAssistantClient, operations: list[Any]
) -> None:
    """Fail closed when an operations-mode batch targets a group/aggregate
    entity together with one or more of its own members.

    Confirmed live (2026-08-23): Home Assistant (Hue Room/Zone groups in
    particular) fans a service call on the GROUP entity out to every member
    regardless of what else is in the same batch -- an operations batch
    that turned off a Hue Room group plus 4 of its 5 members (deliberately
    omitting the 5th, to exclude it) still turned the 5th member off too,
    purely from the group row's own cascade. Listing a member row
    separately does not shield it, so this fails the WHOLE batch closed
    (nothing dispatched) rather than silently letting the group row's
    cascade override an exclusion operations mode has no way to express.

    Fails closed on its own states-fetch failure too: an unverifiable batch
    is not a verified-safe one, and this is the same infrastructure-failure
    stance the tool takes for any read it cannot verify.
    ``client.get_states()`` itself now raises ``HomeAssistantConnectionError``
    rather than swallowing a malformed response to ``[]`` (see its
    docstring in ``rest_client.py``) -- that used to be the actual fail-OPEN
    hole here: an HA hiccup silently produced an empty states list, which
    read as "verified, no conflicts" instead of "could not verify".

    A single-entity (or empty/all-malformed) batch cannot contain a
    group/member conflict by construction, so the states fetch is skipped
    entirely for it. Every batch with 2+ distinct entities still pays one
    uncached, full ``GET /states`` here regardless of whether any of them
    turn out to be a group -- this trades that fixed per-call cost for
    simplicity over fetching only the batch's own (and transitively
    reachable) entities, which would need N concurrent per-entity reads
    instead of one bulk one and is bounded by batch size rather than
    instance size. Revisit if that cost becomes a real bottleneck.
    """
    entity_ids = {
        op["entity_id"]
        for op in operations
        if isinstance(op, dict) and isinstance(op.get("entity_id"), str)
    }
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
    # Prefer naming the members that will be silently AFFECTED (not in the
    # batch, so nothing else in the call protects them) over the ones
    # merely redundant with the group's own row -- the redundant rows are
    # harmless and not what the caller needs to fix. Falls back to naming
    # the redundant ones only when every member is already accounted for
    # (no unlisted ones exist to report).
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
    # A scene conflict is still real (see _find_group_member_conflicts'
    # docstring), but selector mode cannot express "act on most of a scene
    # while excluding some" -- scene is never an aggregate root there. That
    # remedy sentence is only worth offering when at least one conflict is
    # a real, selector-expressible aggregate.
    non_scene_conflict = any(
        not any(group.startswith(f"{d}.") for d in _NON_AGGREGATE_ROOT_DOMAINS)
        for group in conflicts
    )
    selector_remedy = (
        " To act on most of a group while excluding specific members, use "
        "selector mode instead: exclude_entity_ids goes INSIDE selector, not "
        "as a top-level argument, e.g. "
        '{"selector": {"domain": "light", "area_ids": ["<area_id>"], '
        '"exclude_entity_ids": ["<entity_to_skip>"]}, "action": "off"}. '
        "area_ids/floor_ids must be exact registry IDs (call "
        "ha_list_floors_areas to look them up), not display names."
        if non_scene_conflict
        else ""
    )
    raise_tool_error(
        create_validation_error(
            "This operations batch targets a group/aggregate entity "
            f"together with one or more of its own individual members: {detail}. "
            "Home Assistant applies the action to every member when the "
            "group entity is targeted, regardless of what else is listed "
            "separately -- a member row does not protect or exempt it from "
            "the group's own action, and one absent from the batch entirely "
            "is not excluded by that absence either. Target ONLY the group, "
            "or ONLY the specific member(s) you want affected, never both "
            f"in the same call.{selector_remedy}",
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
) -> str | None:
    """Name the one service-call parameter set beside an ``operations`` batch.

    Batch mode replaces the whole single-call surface: a row carries its own
    entity, action and parameters, so a service-call parameter beside it would
    be silently ignored. Naming the actual offender lets the caller fix it on
    the first try instead of guessing which argument is wrong.
    """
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
    )
    if offender is None:
        return
    raise_tool_error(
        create_validation_error(
            f"'{offender}' is a service-call parameter and cannot be used "
            "with 'operations'. Send either one service call (domain and "
            "service) or an operations batch with no service-call "
            "parameters: each row carries its own entity_id, action and "
            "parameters.",
            parameter=offender,
        )
    )


async def dispatch_operations(
    device_tools: Any,
    operations: Any,
    *,
    parallel: bool,
    ctx: Context | None,
) -> dict[str, Any]:
    """Validate one ``operations`` batch, refuse a group/member mix, dispatch it.

    The per-row validation, the group/aggregate fail-closed guard and the
    "every row failed, so nothing was dispatched" refusal all stay where they
    already are, inside the batch dispatch; this is the entry the merged
    tool's ``operations`` mode uses.
    """
    parsed_operations = _parse_bulk_operations(operations)
    await _reject_operations_group_member_conflicts(
        cast(HomeAssistantClient, device_tools.client), parsed_operations
    )
    result = await device_tools.bulk_device_control(
        operations=parsed_operations, parallel=parallel, ctx=ctx
    )
    return cast(dict[str, Any], result)
