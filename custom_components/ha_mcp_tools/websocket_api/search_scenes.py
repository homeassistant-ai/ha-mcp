"""The scene configurations ``ha_mcp_tools/search`` matches on, as Core gives them."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.components.homeassistant.scene import HomeAssistantScene
from homeassistant.components.scene import DATA_COMPONENT as SCENE_COMPONENT
from homeassistant.core import HomeAssistant

from ..core_tool import call_core_tool_each


def scene_refusal_reasons(scene_refusals: Mapping[str, str]) -> list[str]:
    """The partial reason naming the scenes whose configuration Core refused."""
    if not scene_refusals:
        return []
    return [
        "Core gave no configuration of these scenes, so they were matched "
        "without it: "
        + ", ".join(
            f"{entity_id} ({reason})" for entity_id, reason in scene_refusals.items()
        )
    ]


async def scene_configs_from_core(
    hass: HomeAssistant, context: Any
) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Each scene's configuration, as Core's ``scene__get_config`` tool returns
    it (the state and attributes it sets on each entity), and each scene whose
    configuration Core refused, with Core's reason. Only a scene Home Assistant
    keeps a configuration of is asked for: one from an integration has none."""
    component = hass.data.get(SCENE_COMPONENT)
    entity_ids = [
        entity.entity_id
        for entity in (component.entities if component is not None else ())
        if isinstance(entity, HomeAssistantScene)
    ]
    answers = await call_core_tool_each(
        hass,
        context,
        "scene__get_config",
        [{"entity_id": entity_id} for entity_id in entity_ids],
    )
    configs: dict[str, dict[str, Any]] = {}
    refusals: dict[str, str] = {}
    for entity_id, (ok, answer) in zip(entity_ids, answers, strict=True):
        if ok:
            configs[entity_id] = answer["config"]
        else:
            refusals[entity_id] = str(answer.get("error_text") or answer.get("error"))
    return configs, refusals
