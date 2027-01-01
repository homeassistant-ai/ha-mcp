"""What ha_get_entity adds from Core's own tools for one entity: its details
(``config__get_entity_details``), a vacuum's rooms (``vacuum__get_segments``)
and what is related to it (``search__get_related``)."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..errors import ErrorCode
from .coercion import JSON_STRING_COERCION
from .core_reads import CoreCall, ask_core_tools
from .helpers import (
    extract_tool_error_message,
    structured_error_body,
    tool_error_code,
    tool_error_from_response,
)
from .related_items import related_call, unavailable
from .response_helpers import warn_ignored

EntityPart = Literal["details", "vacuum_segments"]
IncludeParts = Annotated[
    list[EntityPart] | None,
    JSON_STRING_COERCION,
    Field(
        description=(
            "Add for one entity: 'details' (why it is unavailable: its state, its "
            "device, the config entries behind them with state and error reason, "
            "and their open repairs); 'vacuum_segments' (the rooms a vacuum can "
            "clean and the areas mapped to them, which "
            "ha_set_entity(vacuum_areas=...) sets)."
        ),
        default=None,
    ),
]
_TOOLS: dict[EntityPart, str] = {
    "details": "config__get_entity_details",
    "vacuum_segments": "vacuum__get_segments",
}


class CoreParts(NamedTuple):
    """The caller's request for them."""

    include: list[EntityPart] | None
    related_type: str | None
    related_offset: int

    @property
    def asked(self) -> list[str]:
        """The names of the parameters given; Core judges any related_type."""
        given = self._asdict() | {"related_type": self.related_type is not None}
        return [name for name, value in given.items() if value]

    def calls(self, entity_id: str) -> dict[str, CoreCall]:
        calls: dict[str, CoreCall] = {
            part: CoreCall(_TOOLS[part], {"entity_id": entity_id})
            for part in self.include or []
        }
        if self.related_type is not None:
            calls["related_items"] = related_call(
                "entity", entity_id, self.related_type, self.related_offset
            )
        return calls


async def with_core_parts(
    client: Any,
    read: Awaitable[dict[str, Any]],
    entity_id: str | list[str] | None,
    parts: CoreParts,
) -> dict[str, Any]:
    """``read``'s response with the parts asked for beside it.

    Core also has details of an entity without a registry entry, and finds what
    still uses one that is gone, so a refused lookup of a single entity fails the
    call only when Core has nothing either, and then says why.
    """
    if not parts.asked:
        return await read
    refused: ToolError | None = None
    try:
        response = await read
    except ToolError as err:
        if (
            not isinstance(entity_id, str)
            or tool_error_code(err) != ErrorCode.ENTITY_NOT_FOUND
        ):
            raise
        refused = err
        response = {"success": True, "entity_id": entity_id, "entity_entry": None}
        response["warnings"] = [extract_tool_error_message(err)]
    targets = _targets(entity_id, response)
    if len(targets) != 1:
        warn_ignored(response, parts.asked, "for one entity only")
        return response
    if parts.related_type is None and parts.related_offset:
        warn_ignored(response, ["related_offset"], "it needs related_type")
    answers = await ask_core_tools(client, parts.calls(targets[0]))
    problems = [
        unavailable(key, answer.problem)
        for key, answer in answers.items()
        if answer.data is None
    ]
    if refused and len(problems) == len(answers):
        if not problems:
            raise refused
        body = structured_error_body(refused) or {}
        raise tool_error_from_response({**body, "warnings": problems})
    response |= {key: a.data for key, a in answers.items() if a.data is not None}
    if problems:
        response.setdefault("warnings", []).extend(problems)
    return response


def _targets(entity_id: str | list[str] | None, response: dict[str, Any]) -> list[str]:
    """The entities asked for; without an ID, those a unique_id found."""
    if entity_id is not None:
        return [entity_id] if isinstance(entity_id, str) else entity_id
    rows = response.get("entity_entries", [response])
    return [row["entity_id"] for row in rows if "entity_id" in row]
