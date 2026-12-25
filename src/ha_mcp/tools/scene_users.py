"""Who still references a scene that is being removed."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .component_advice import component_unusable_warning
from .component_api import ask_component
from .no_component import no_component_only
from .util_helpers import search_related


@dataclass(frozen=True)
class SceneUsers:
    """Who still references a scene, read before it is deleted. One field is
    set: which, says how far the read got."""

    # The automations and scripts the component found, by Core's item type.
    users: dict[str, list[str]] | None = None
    # Core's whole related answer, where no component names the users.
    related: dict[str, Any] | None = None
    # Why Core's related search gave no answer.
    unread: str | None = None


async def read_scene_users(client: Any, entity_id: str) -> SceneUsers:
    """The automations and scripts Core finds referencing ``entity_id``,
    through the component; where none answers, Core's whole related set."""
    found = await ask_component(client, "entity_users", entity_id=entity_id)
    if found is None:
        return await _related_without_component(client, entity_id)
    return SceneUsers(users={k: v for k, v in found.items() if v})


@no_component_only
async def _related_without_component(client: Any, entity_id: str) -> SceneUsers:
    """A failed search only warns: it must not keep the scene alive."""
    failed: list[str] = []
    related = await search_related(client, "scene", entity_id, failed)
    return SceneUsers(related=related, unread=failed[0] if failed else None)


def report_scene_users(
    entity_id: str, found: SceneUsers, result: dict[str, Any]
) -> None:
    """Add what still references the deleted scene to ``result``."""
    if found.users:
        result["referenced_by"] = found.users
    elif found.related:
        result["related"] = found.related
        result.setdefault("warnings", []).append(
            component_unusable_warning(
                None,
                "the automations and scripts that use the scene are not listed on "
                "their own",
            )
        )
    elif found.unread:
        result.setdefault("warnings", []).append(found.unread)
