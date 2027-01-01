"""ha_set_entity's ``vacuum_areas``: which of a vacuum's segments (rooms) belong
to which areas, written by Core's own ``vacuum__set_area_mapping``."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from ..client.rest_client import HomeAssistantError
from ..errors import ErrorCode, create_error_response
from .coercion import JSON_STRING_COERCION
from .component_advice import raise_component_unusable
from .component_api import get_component_caps, write_through_component
from .core_reads import core_answer
from .core_refusals import failure_warning
from .helpers import raise_tool_error
from .response_helpers import warn_ignored

VacuumAreas = Annotated[
    list[dict[str, Any]] | None,
    JSON_STRING_COERCION,
    Field(
        description=(
            "Vacuums only: the segments (rooms) that belong to each area, as "
            '[{"area_id": "kitchen", "segment_ids": ["3"]}]. Replaces the whole '
            "mapping, so also give the areas that stay the same; "
            "ha_get_entity(include=['vacuum_segments']) reads both. Needs Home "
            "Assistant 2027.1 and the ha_mcp_tools component."
        ),
        default=None,
    ),
]
_TOOL = "vacuum__set_area_mapping"


async def write_vacuum_areas(
    client: Any,
    entity_id: str,
    areas: list[dict[str, Any]] | None,
    options: dict[str, dict[str, Any]] | None,
    updates_made: list[str],
    notes: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """The vacuum options as Core now stores them and the registry entry; both
    empty without ``areas``. What Core's tool refuses raises before anything is
    written. The mapping is itself one of the entity's vacuum options, so
    ``options`` for that domain are left out with a note."""
    if areas is None:
        return {}, {}
    reply = await write_through_component(
        client,
        "core_tools",
        {"entity_id": entity_id, "vacuum_areas": areas},
        calls=[{"tool": _TOOL, "args": {"entity_id": entity_id, "areas": areas}}],
    )
    if reply is None:
        raise_component_unusable(
            await get_component_caps(client), "the vacuum's areas were not set"
        )
    answer = core_answer(_TOOL, reply["answers"][0])
    if answer.data is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                answer.problem,
                context={"entity_id": entity_id, "vacuum_areas": areas},
                suggestions=[
                    "ha_get_entity(include=['vacuum_segments']) lists the segments"
                ],
            )
        )
    updates_made.append(f"vacuum_areas={answer.data['areas']}")
    if options and "vacuum" in options:
        said: dict[str, Any] = {}
        warn_ignored(said, ["options.vacuum"], "vacuum_areas sets the same options")
        notes += said["warnings"]
    entry: dict[str, Any] = {}
    try:
        entry = await client.run_ws_command(
            {"type": "config/entity_registry/get", "entity_id": entity_id}
        )
    except HomeAssistantError as unread:
        notes.append(failure_warning("The areas were set, but not read back", unread))
    return {"vacuum": entry.get("options", {}).get("vacuum", {})}, entry
