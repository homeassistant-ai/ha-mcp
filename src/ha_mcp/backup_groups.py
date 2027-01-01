"""A group's snapshot from the state API, restored with the group.set service."""

from __future__ import annotations

from typing import Any

from .backup_engine.handlers import DomainHandler
from .backup_ha_io import rest_get_or_none, ws_send


async def fetch_group(client: Any, entity_id: str) -> Any:
    eid = entity_id if entity_id.startswith("group.") else f"group.{entity_id}"
    state = await rest_get_or_none(client, client.state_path(eid))
    if state is None:
        return None
    attrs = state.get("attributes", {}) if isinstance(state, dict) else {}
    return {
        "object_id": eid.split(".", 1)[1],
        "name": attrs.get("friendly_name"),
        "entities": attrs.get("entity_id", []),
        "icon": attrs.get("icon"),
    }


async def restore_group(client: Any, entity_id: str, config: Any) -> Any:
    """Replay the snapshot's fields, held under group.set's own names, to
    group.set; Core's schema judges them. A field the group did not have
    (None) is left out."""
    object_id = config.get("object_id") or entity_id.split(".", 1)[-1]
    service_data: dict[str, Any] = {
        **{key: value for key, value in config.items() if value is not None},
        "object_id": object_id,
    }
    group_set = {"type": "call_service", "domain": "group", "service": "set"}
    return await ws_send(client, {**group_set, "service_data": service_data})


def _stored_ids(entity_id: str) -> tuple[str, ...]:
    """A group's snapshots are kept under its object id, but captures made
    before by ``group.<object_id>`` kept the prefix, so a group's id takes both
    forms."""
    bare = entity_id.removeprefix("group.")
    return (bare, f"group.{bare}")


HANDLER = DomainHandler(
    "group",
    fetch_group,
    restore_group,
    normalize_id=lambda entity_id: entity_id.removeprefix("group."),
    stored_ids=_stored_ids,
)
