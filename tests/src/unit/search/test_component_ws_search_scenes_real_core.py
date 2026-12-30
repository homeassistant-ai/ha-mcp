"""``ha_mcp_tools/search`` scene hits on a real ``hass``.

A scene is matched on the configuration Core's ``scene__get_config`` tool
returns; the search runs through Core's WebSocket API (``component_ws``).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.components.scene import Scene
from homeassistant.components.scene.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform
from pytest_homeassistant.typing import MockHAClientWebSocket

from .._component_core import ws_result
from .._core_setup import add_test_entry
from .._core_setup import set_up_domain as _set_up


@pytest.fixture(autouse=True)
async def core_llm_api(hass: HomeAssistant) -> None:
    """Core's LLM API, whose ``scene__get_config`` tool gives a scene's
    configuration; ``llm`` is in the component's manifest dependencies."""
    assert await async_setup_component(hass, "llm", {})


async def _search(ws: MockHAClientWebSocket, **params: Any) -> Any:
    return await ws_result(ws, "ha_mcp_tools/search", **params)


async def test_a_scene_matches_by_name_and_never_sends_a_body(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    await _set_up(
        hass,
        "scene",
        [
            {
                "id": "scn-1",
                "name": "Movie Night",
                "icon": "mdi:movie",
                "entities": {"light.tv": "on", "media_player.lr": "playing"},
            }
        ],
    )

    result = await _search(component_ws, query="movie", include_config=True)

    (hit,) = result["scenes"]
    assert hit["friendly_name"] == "Movie Night"
    assert "source" not in hit
    assert "config_hint" not in hit
    assert hit["match_in_name"] is True
    assert hit["config"] is None


async def test_a_scene_matches_an_entity_it_sets(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """ "Which scenes touch light.porch" finds the scene by its entity ids."""
    await _set_up(
        hass,
        "scene",
        [{"id": "scn-2", "name": "Evening", "entities": {"light.porch": "on"}}],
    )

    result = await _search(component_ws, query="light.porch", include_config=True)

    (hit,) = result["scenes"]
    assert hit["match_in_config"] is True
    assert hit["config"] is None


async def test_a_value_a_scene_sets_is_matched_but_not_sent(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The scene is matched on the configuration Core's scene__get_config
    tool returns, and its body is not sent."""
    await _set_up(
        hass,
        "scene",
        [
            {
                "id": "scn-1",
                "name": "Movie Night",
                "entities": {"light.tv": {"state": "on", "effect": "candleglow"}},
            }
        ],
    )

    by_value = await _search(component_ws, query="candleglow", include_config=True)

    (hit,) = by_value["scenes"]
    assert (hit["entity_id"], hit["match_in_config"]) == ("scene.movie_night", True)
    assert hit["config"] is None
    assert "candleglow" not in json.dumps(by_value)


class _IntegrationScene(Scene):
    """A scene from an integration, which Core gives no configuration."""

    def __init__(self, name: str, device: DeviceInfo | None = None) -> None:
        self._attr_name = name
        self._attr_unique_id = name
        self._attr_has_entity_name = device is not None
        self._attr_device_info = device

    async def async_activate(self, **kwargs: Any) -> None:
        """Not activated here."""


async def test_a_scene_from_an_integration_is_matched_on_its_name(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """Core keeps no configuration of it, so only its name is matched; the scene
    next to it is still matched on the value it sets."""
    await _set_up(
        hass,
        "scene",
        [
            {
                "id": "scn-g",
                "name": "Evening",
                "entities": {"light.tv": {"state": "on", "effect": "glow"}},
            }
        ],
    )
    setup_test_component_platform(
        hass, "scene", [_IntegrationScene("Glow party")], from_config_entry=True
    )
    assert await hass.data[DATA_COMPONENT].async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()

    result = await _search(component_ws, query="glow")

    assert sorted(
        (hit["entity_id"], hit["match_in_name"], hit["match_in_config"])
        for hit in result["scenes"]
    ) == [("scene.evening", False, True), ("scene.glow_party", True, False)]
    assert result["partial"] is False


async def test_a_renamed_scene_is_found_by_the_name_home_assistant_shows(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    entity_registry: er.EntityRegistry,
) -> None:
    await _set_up(
        hass, "scene", [{"id": "scn-1", "name": "Movie Night", "entities": {}}]
    )
    entity_registry.async_update_entity("scene.movie_night", name="Cinema Zed")
    await hass.async_block_till_done()

    result = await _search(component_ws, query="cinema zed", search_types=["scene"])

    (hit,) = result["scenes"]
    assert (hit["entity_id"], hit["friendly_name"]) == (
        "scene.movie_night",
        "Cinema Zed",
    )


async def test_a_scene_on_a_device_is_found_by_the_name_home_assistant_shows(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """MQTT and Hue name a scene after its device: "Living Zquoom Relax"."""
    await _set_up(hass, "scene", [])
    device = DeviceInfo(identifiers={("test", "zquoom")}, name="Living Zquoom")
    scene = _IntegrationScene("Relax", device)
    setup_test_component_platform(hass, "scene", [scene], from_config_entry=True)
    assert await hass.data[DATA_COMPONENT].async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()

    result = await _search(
        component_ws, query="living zquoom relax", search_types=["scene"]
    )

    (hit,) = result["scenes"]
    assert hit["friendly_name"] == "Living Zquoom Relax"
