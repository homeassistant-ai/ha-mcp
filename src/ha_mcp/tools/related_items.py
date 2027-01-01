"""What uses an entity or a device, by type and with names, from Core's own
``search__get_related``."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from .core_reads import CoreCall, ask_core_tools
from .response_helpers import warn_ignored

RelatedType = Annotated[
    str | None,
    Field(
        description=(
            "Add related_items: the items related to this one (what uses it, and "
            "where it belongs), per type with total and each item's ID and name. "
            "'all', or one type such as 'automation', 'script', 'scene' or "
            "'group'. Home Assistant does not search dashboards, nor automations "
            "disabled in the entity registry, so an empty answer does not prove "
            "that nothing uses it. A config entry is named by Home Assistant's "
            "short ID for it, '<domain>:<end of its entry_id>'."
        ),
        default=None,
    ),
]
RelatedOffset = Annotated[
    int,
    Field(
        description=(
            "The next page of related_items: that type's next_offset, with "
            "related_type set to the type."
        ),
        default=0,
        ge=0,
    ),
]


def related_call(
    item_type: str, item_id: str, related_type: str, offset: int
) -> CoreCall:
    args: dict[str, Any] = {
        "item_type": item_type,
        "item_id": item_id,
        "include_disabled": True,
        "offset": offset,
    }
    if related_type != "all":
        args["type"] = related_type
    return CoreCall("search__get_related", args)


async def add_related_items(
    client: Any,
    response: dict[str, Any],
    device_id: str | None,
    related_type: str | None,
    offset: int,
) -> dict[str, Any]:
    """Add ``related_items`` to ha_get_device's answer for one device."""
    if related_type is None:
        if offset:
            warn_ignored(response, ["related_offset"], "it needs related_type")
        return response
    if device_id is None:
        warn_ignored(response, ["related_type"], "it takes one device")
        return response
    call = related_call("device", device_id, related_type, offset)
    answer = (await ask_core_tools(client, {"related_items": call}))["related_items"]
    if answer.data is None:
        response.setdefault("warnings", []).append(
            unavailable("related_items", answer.problem)
        )
    else:
        response["related_items"] = answer.data
    return response


def unavailable(key: str, problem: str) -> str:
    """The warning for a part of the answer that Core did not give."""
    return f"{key} unavailable: {problem}"
