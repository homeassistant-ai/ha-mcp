"""The component's ``entity_lookup`` under the scene tools.

Scenes live in ``scenes.yaml`` on a real ``hass``; the server's own client
talks to Core and to the component's commands registered on it
(``component_core_client``), so every registry answer is Core's.
"""

from __future__ import annotations

from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import ws_waiters
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools

from .._config_dir_yaml import setup_scenes


async def _removal_waits_on(client: HomeAssistantClient, scene_id: str) -> str:
    """Remove ``scene_id`` and return the entity the removal waited to go."""
    real = ws_waiters.wait_for_entity_removed
    with patch.object(ws_waiters, "wait_for_entity_removed", wraps=real) as wait:
        result = await ConfigSceneTools(client).ha_config_remove_scene(
            scene_id=scene_id, wait=True
        )
    assert result["success"] is True
    assert "warnings" not in result, result
    assert wait.await_args is not None
    entity_id: str = wait.await_args.args[1]
    return entity_id


async def test_a_scene_sharing_a_unique_id_with_a_light_resolves_to_the_scene(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
) -> None:
    """The light's ``unique_id`` collides with the scene's storage key; the
    removal's ``domain="scene"`` narrowing never picks the light."""
    await setup_scenes(
        hass,
        [{"id": "movie_night", "name": "Movie Night", "entities": {"light.x": "on"}}],
    )
    entity_registry.async_get_or_create(
        "light", "hue", "movie_night", suggested_object_id="movie_night"
    )
    hass.states.async_set("light.movie_night", "on")

    assert await _removal_waits_on(component_core_client, "movie_night") == (
        "scene.movie_night"
    )


async def test_a_scene_named_apart_from_its_key_resolves_by_unique_id(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core derives a scene's entity_id from its name, not its storage key."""
    await setup_scenes(
        hass,
        [
            {
                "id": "night_light_led_desk_strip",
                "name": "LED desk strip night light",
                "entities": {"light.x": "on"},
            }
        ],
    )

    entity_id = await _removal_waits_on(
        component_core_client, "night_light_led_desk_strip"
    )

    assert entity_id == "scene.led_desk_strip_night_light"
