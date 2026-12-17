"""Who still references a scene that is being removed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .component_advice import component_remedy
from .component_api import ask_component
from .util_helpers import search_related


@dataclass(frozen=True)
class SceneUsers:
    """Who still references a scene, read before it is deleted."""

    users: dict[str, list[str]]
    # Core's whole related answer, where no component names the users.
    related: dict[str, Any] | None
    failed: list[str]


async def read_scene_users(client: Any, entity_id: str) -> SceneUsers:
    """Core's automations and scripts referencing ``entity_id``. A failed read
    only warns: it must not keep the scene alive."""
    failed: list[str] = []
    try:
        found = await ask_component(client, "entity_users", entity_id=entity_id)
    except ToolError as exc:
        failed.append(str(exc))
        found = {}
    related = None
    if found is None:
        related = await search_related(client, "scene", entity_id, failed)
    users = {k: v for k, v in (found or {}).items() if v}
    return SceneUsers(users, related, failed)


def report_scene_users(
    client: Any, entity_id: str, found: SceneUsers, result: dict[str, Any]
) -> None:
    """Add what still references the deleted scene to ``result``."""
    if found.users:
        result["referenced_by"] = found.users
        names = ", ".join(sorted(i for ids in found.users.values() for i in ids))
        result.setdefault("warnings", []).append(
            f"{entity_id} was deleted while still referenced by {names}; "
            "update or remove those references."
        )
    elif found.related:
        result["related"] = found.related
        result.setdefault("warnings", []).append(
            f"related is Home Assistant's whole related set for {entity_id}; "
            "the ha_mcp_tools component narrows it to the automations and "
            f"scripts that still reference the scene. {component_remedy(client)}"
        )
    elif found.failed:
        result.setdefault("warnings", []).append(
            "Could not check which automations and scripts use "
            f"{entity_id} ({found.failed[0]})"
        )
