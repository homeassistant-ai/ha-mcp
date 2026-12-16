"""Home Assistant's target block, resolved for a service call (#2632).

``target`` is the shape Core's WebSocket ``call_service`` takes. A device,
area, floor or label member is expanded by Core's own ``extract_from_target``
command — the expansion its ``call_service`` applies — so the call reaches
every matching entity.

Nothing here dispatches. It answers the entity list a dispatch carries, and a
warning for each ID Core could not find.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..client.rest_client import HomeAssistantClient
from ..errors import create_validation_error
from .helpers import raise_core_refusal, raise_tool_error

# The members Home Assistant's WebSocket ``call_service`` target block takes.
TARGET_SCOPE_KEYS = ("device_id", "area_id", "floor_id", "label_id")
TARGET_KEYS = ("entity_id", *TARGET_SCOPE_KEYS)


@dataclass(frozen=True)
class ResolvedTarget:
    """A target block, resolved to the entity list the dispatch carries.

    ``expanded`` counts the entities a scope member (device, area, floor, label)
    resolved to, and is 0 for a target that named its entities already. More
    than one means the call has no single entity to watch, so it is not
    state-confirmed: waiting would poll for the literal composite id.
    """

    entity_id: str | None
    expanded: int = 0
    warnings: tuple[str, ...] = ()

    @property
    def expands_to_many(self) -> bool:
        return self.expanded > 1


def target_member_ids(value: Any) -> list[str]:
    """The entity IDs in ``target.entity_id``: a string, a CSV or a list."""
    if isinstance(value, str):
        parts: list[Any] = value.split(",")
    elif isinstance(value, (list, tuple)):
        parts = list(value)
    else:
        raise_tool_error(
            create_validation_error(
                "target.entity_id must be a string or a list of strings",
                parameter="target",
            )
        )
    ids: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            raise_tool_error(
                create_validation_error(
                    "target.entity_id must hold only strings", parameter="target"
                )
            )
        ids.extend(chunk.strip() for chunk in part.split(",") if chunk.strip())
    return ids


def parse_target_block(target: Any) -> dict[str, list[str]]:
    """The IDs in each member of a target block, validated and normalized.

    ``target`` is the shape Home Assistant's WebSocket ``call_service`` takes.
    Each member is an ID or a list of IDs; ``entity_id`` also takes the CSV
    string the ``entity_id`` parameter takes. An unknown member, an empty
    member and an empty block are refused here, before any round trip.
    """
    if not isinstance(target, dict):
        raise_tool_error(
            create_validation_error(
                "target must be an object with entity_id, device_id, area_id, "
                "floor_id or label_id",
                parameter="target",
            )
        )
    unknown = sorted(set(target) - set(TARGET_KEYS))
    if unknown:
        raise_tool_error(
            create_validation_error(
                f"target does not take {', '.join(unknown)}; it takes "
                f"{', '.join(TARGET_KEYS)}",
                parameter="target",
            )
        )
    ids: dict[str, list[str]] = {}
    for key in TARGET_KEYS:
        value = target.get(key)
        if value is None:
            continue
        if key == "entity_id":
            ids[key] = target_member_ids(value)
        elif isinstance(value, str):
            ids[key] = [chunk.strip() for chunk in value.split(",") if chunk.strip()]
        elif isinstance(value, (list, tuple)) and all(
            isinstance(item, str) for item in value
        ):
            ids[key] = [item.strip() for item in value if item.strip()]
        else:
            raise_tool_error(
                create_validation_error(
                    f"target.{key} must be an ID or a list of IDs",
                    parameter="target",
                )
            )
    if "entity_id" in ids and not ids["entity_id"]:
        raise_tool_error(
            create_validation_error("target.entity_id is empty", parameter="target")
        )
    if not any(ids.values()):
        raise_tool_error(
            create_validation_error(
                "target is empty: give entity_id, device_id, area_id, floor_id "
                "or label_id, or omit target",
                parameter="target",
            )
        )
    return ids


async def resolve_target(
    client: HomeAssistantClient,
    target: dict[str, Any] | None,
    entity_id: str | None,
) -> ResolvedTarget:
    """The entity list to dispatch, and a warning for each ID Core missed.

    ``target.entity_id`` alone needs no round trip: it is the dispatch target
    already. A device, area, floor or label member goes to Core's
    ``extract_from_target`` command — the expansion its own ``call_service``
    applies — so the call reaches every matching entity. The top-level
    ``entity_id`` parameter wins over ``target.entity_id`` (the rule that
    already applies to an ``entity_id`` inside ``data``), and beside a scope
    member it joins the resolved set.
    """
    if target is None:
        return ResolvedTarget(entity_id)
    members = parse_target_block(target)
    if entity_id is not None and entity_id.strip():
        members["entity_id"] = target_member_ids(entity_id)
    selected = members.get("entity_id", [])
    if not any(members.get(key) for key in TARGET_SCOPE_KEYS):
        return ResolvedTarget(",".join(selected))
    block = {key: value for key, value in members.items() if value}
    reply = await client.send_websocket_message(
        {"type": "extract_from_target", "target": block}
    )
    if not reply.get("success"):
        raise_core_refusal("extract_from_target failed", reply)
    result: dict[str, Any] = reply.get("result") or {}
    resolved = sorted(str(item) for item in result.get("referenced_entities") or [])
    entities = list(dict.fromkeys([*selected, *resolved]))
    missing = {
        key: sorted(value)
        for key, value in result.items()
        if key.startswith("missing_") and value
    }
    if not entities:
        names = "; ".join(
            f"{key.removeprefix('missing_')} {', '.join(value)}"
            for key, value in missing.items()
        )
        raise_tool_error(
            create_validation_error(
                "target matches no entities" + (f" ({names})" if names else ""),
                parameter="target",
                context=missing or None,
                suggestions=[
                    (
                        "Check the area, floor, device or label ID first "
                        "(ha_list_floors_areas lists areas and floors)"
                    ),
                    (
                        "Core resolves a target to its primary entities; name a "
                        "diagnostic entity in target.entity_id"
                    ),
                ],
            )
        )
    return ResolvedTarget(
        ",".join(entities),
        expanded=len(entities),
        warnings=tuple(
            f"Home Assistant found no {key.removeprefix('missing_')[:-1]} "
            f"{', '.join(value)}; the target's other matches were dispatched."
            for key, value in missing.items()
        ),
    )
