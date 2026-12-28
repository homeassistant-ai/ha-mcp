"""Recorder pages through the component, or Core's unpaged WebSocket read."""

from typing import Any

from ..client.exceptions import HomeAssistantCommandError
from ..errors import ErrorCode, create_error_response, create_validation_error
from ..history_summary import summarize_states
from .coercion import parse_string_list_param
from .component_advice import component_unusable_warning
from .component_api import ask_component, component_failed, get_component_caps
from .core_refusals import raise_core_refusal
from .helpers import raise_tool_error
from .no_component import no_component_only
from .recorder_errors import raise_recorder_refusal


def history_fields(fields: str | list[str] | None) -> list[str] | None:
    try:
        return (
            parse_string_list_param(fields, "fields", allow_csv=True)
            if fields is not None
            else None
        )
    except ValueError as exc:
        raise_tool_error(create_validation_error(str(exc), parameter="fields"))


async def resolve_entities(
    client: Any, ids: str | list[str] | None, target: dict[str, Any] | None
) -> tuple[list[str], list[str]]:
    """The entities to read, and a warning for each target ID Core did not find."""
    if target is None:
        # An empty string is sent to Core as given.
        return _parse_entity_ids([] if ids is None else ids), []
    selected = _parse_entity_ids(ids) if ids else []
    resolved = await _resolve_target(client, target)
    entities = list(
        dict.fromkeys([*selected, *sorted(resolved["referenced_entities"])])
    )
    missing = {
        key: sorted(value)
        for key, value in resolved.items()
        if key.startswith("missing_") and value
    }
    warnings = [
        f"Home Assistant found no {key.removeprefix('missing_')[:-1]} "
        f"{', '.join(value)}; the target's other matches were read."
        for key, value in missing.items()
    ]
    if not entities:
        # What Core leaves out comes from Core: the same target resolved with
        # its non-primary entities.
        whole = await _resolve_target(client, target, primary_entities_only=False)
        if left_out := sorted(whole["referenced_entities"]):
            warnings.append(
                "Home Assistant resolved the target to no primary entities; "
                f"it also holds {', '.join(left_out)}, which entity_ids can name."
            )
    return entities, warnings


def _parse_entity_ids(entity_ids: str | list[str]) -> list[str]:
    """Parse entity_ids parameter into a list of strings."""
    if isinstance(entity_ids, str):
        if entity_ids.startswith("["):
            # Belt-and-suspenders: JSON_STRING_COERCION on the param already
            # parses a JSON-array string to a list upstream, so a string reaching
            # here is normally CSV/single. This branch stays as a fallback.
            parsed_ids = parse_string_list_param(entity_ids, "entity_ids")
            if parsed_ids is None:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_MISSING_PARAMETER,
                        "entity_ids is required",
                        suggestions=["Provide at least one entity ID"],
                    )
                )
            return parsed_ids
        elif "," in entity_ids:
            result = [e.strip() for e in entity_ids.split(",") if e.strip()]
            if not result:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_MISSING_PARAMETER,
                        "entity_ids is required",
                        suggestions=["Provide at least one entity ID"],
                    )
                )
            return result
        else:
            return [entity_ids.strip()]
    if not entity_ids:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_MISSING_PARAMETER,
                "entity_ids is required",
                suggestions=["Provide at least one entity ID"],
            )
        )

    return entity_ids


async def _resolve_target(
    client: Any, target: dict[str, Any], **options: bool
) -> dict[str, Any]:
    """Core's own expansion of a target, with what it could not find."""
    try:
        result: dict[str, Any] = await client.run_ws_command(
            {"type": "extract_from_target", "target": target, **options}
        )
    except HomeAssistantCommandError as refusal:
        raise_core_refusal("extract_from_target failed", refusal)
    return result


async def history_pages(
    client: Any,
    query: dict[str, Any],
    limit: int,
    offset: int,
    order: str,
    start: float,
    until: float | None,
) -> tuple[dict[str, Any], list[str]]:
    options = {"summary_until": until} if until is not None else {}
    answer = await ask_component(
        client,
        "history_page",
        query=query,
        limit=limit,
        offset=offset,
        order=order,
        **options,
    )
    if answer is not None and isinstance(answer.get("entities"), dict):
        return answer["entities"], []
    if answer == {}:
        # The component's answer to a query it leaves to Core's own command:
        # Core gives the refusal and its code, or its empty history for a read
        # of no entities.
        if not await _core_history(client, query):
            return {}, []
    if answer is not None:
        component_failed("ha_mcp_tools/history_page", "reply without entities")
    return await _core_history_pages(client, query, limit, offset, order, start, until)


async def _core_history(client: Any, query: dict[str, Any]) -> dict[str, Any]:
    """Core's own history for ``query``; its refusal is the tool's error."""
    try:
        rows: dict[str, Any] = await client.run_ws_command(
            {"type": "history/history_during_period", **query}
        )
    except HomeAssistantCommandError as refusal:
        raise_recorder_refusal("history", refusal, query["entity_ids"])
    return rows


@no_component_only
async def _core_history_pages(
    client: Any,
    query: dict[str, Any],
    limit: int,
    offset: int,
    order: str,
    start: float,
    until: float | None,
) -> tuple[dict[str, Any], list[str]]:
    history = await _core_history(client, query)
    pages: dict[str, Any] = {}
    for entity_id, all_rows in history.items():
        rows = all_rows
        if until is not None:
            # Core can answer past the clock reading the summary ends at.
            rows = [row for row in all_rows if row["lu"] < until]
            page: dict[str, Any] = {
                "summary": summarize_states(rows, start, until, limit)
            }
        else:
            ordered = rows if order == "asc" else rows[::-1]
            page = {
                "states": ordered[offset : offset + limit],
                "total_count": len(rows),
            }
        pages[entity_id] = {**page, "first": rows[0]["lu"] if rows else None}
    warning = component_unusable_warning(
        await get_component_caps(client), "the full history window was downloaded"
    )
    return pages, [warning]
