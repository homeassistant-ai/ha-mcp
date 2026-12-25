"""A scene Core's scene config API does not store, read as Core loaded it.

The config API serves ``scenes.yaml`` only. Core's own ``scene__get_config``
tool, called in process by the component, also answers for a scene defined in
YAML or made by ``scene.create``, and says why another has no configuration.
"""

from __future__ import annotations

from typing import Any

from ..client.rest_client import SceneStorageConfigNotFoundError
from .component_api import ask_component
from .scene_checks import raise_scene_not_storage_error


async def read_unstored_scene(
    client: Any, missing: SceneStorageConfigNotFoundError
) -> dict[str, Any]:
    """The get response for a scene with no stored config: Core's answer, or
    CONFIG_NOT_FOUND led by its refusal. A disabled scene is not loaded."""
    entity_id = f"scene.{missing.scene_id.removeprefix('scene.')}"
    reply = None
    if not missing.disabled:
        reply = await ask_component(client, "scene_config", entity_id=entity_id)
    if reply and "config" in reply:
        return {
            "success": True,
            "action": "get",
            "scene_id": entity_id,
            "entity_id": entity_id,
            "config": reply["config"],
            "source": {"kind": "loaded", "editable": False},
        }
    await raise_scene_not_storage_error(
        client,
        missing.scene_id,
        missing.platform,
        core=(reply or {}).get("refusal", ""),
        disabled=missing.disabled,
        read=True,
    )
