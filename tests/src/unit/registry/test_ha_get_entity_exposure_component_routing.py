"""The exposure listing behind ``ha_get_entity``, on a real ``hass``.

Core's ``homeassistant/expose_entity/list`` gives a bare ``{entity_id:
{assistant: True}}`` map, which the listing passes on. The component's
``entity_enrich`` names the listed entities in ``entity_info``; without it the
listing is Core's map alone. The warning that says why is pinned in
``test_entity_component_real_core.py``. Registries and exposure settings are
Core's own.
"""

from __future__ import annotations

from typing import NamedTuple

import pytest
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools.websocket_api.constants import WS_INFO
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.entity_registry_reads import WS_ENTITY_ENRICH
from ha_mcp.tools.tools_entities import EntityTools

from .._component_frames import BOTH_SETTINGS, held, observed

CORE_LIST = "homeassistant/expose_entity/list"


class Home(NamedTuple):
    """A lamp exposed to Assist and a fan exposed to Alexa."""

    lamp: str
    fan: str
    area: str


@pytest.fixture
async def client(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "config", {})
    return component_core_client


@pytest.fixture
async def home(hass: HomeAssistant, client: HomeAssistantClient) -> Home:
    area = ar.async_get(hass).async_create("Kitchen")
    registry = er.async_get(hass)
    lamp = registry.async_get_or_create("light", "test", "lamp").entity_id
    fan = registry.async_get_or_create("fan", "test", "fan").entity_id
    registry.async_update_entity(lamp, area_id=area.id)
    async_expose_entity(hass, "conversation", lamp, True)
    async_expose_entity(hass, "cloud.alexa", fan, True)
    return Home(lamp, fan, area.name)


def _core_map(home: Home) -> dict[str, dict[str, bool]]:
    return {home.lamp: {"conversation": True}, home.fan: {"cloud.alexa": True}}


async def test_the_listing_keeps_cores_map_and_names_each_entity(
    hass: HomeAssistant, client: HomeAssistantClient, home: Home
) -> None:
    # Without a registry entry Core keeps the setting in its store.
    async_expose_entity(hass, "cloud.alexa", "scene.movie", True)
    hass.states.async_set("scene.movie", "on", {"friendly_name": "Movie night"})

    with observed(hass, CORE_LIST) as lists:
        resp = await EntityTools(client).ha_get_entity()

    reply = await client.send_websocket_message({"type": CORE_LIST})
    assert resp["exposed_entities"] == reply["result"]["exposed_entities"]
    assert resp["exposed_entities"] == {
        **_core_map(home),
        "scene.movie": {"cloud.alexa": True},
    }
    assert resp["count"] == 3
    assert set(resp["entity_info"]) == {home.lamp, home.fan, "scene.movie"}
    assert resp["entity_info"][home.lamp]["area"] == home.area
    # The only name Home Assistant has for an entity without a registry entry.
    scene = resp["entity_info"]["scene.movie"]
    assert (scene["full_name"], scene["friendly_name"]) == (None, "Movie night")
    assert "warnings" not in resp
    assert len(lists) == 1


@BOTH_SETTINGS
async def test_an_info_timeout_keeps_cores_settings_and_list(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    home: Home,
    monkeypatch: pytest.MonkeyPatch,
    fallback: bool,
) -> None:
    tools = EntityTools(client)
    async with held(hass, WS_INFO, monkeypatch, client=client):
        result = await tools.ha_get_entity()

    assert result["success"] and result["partial"] and "settings" in result
    assert result["exposed_entities"] == _core_map(home)
    assert "entity_info" not in result
    assert "timeout" in str(result["warnings"]).lower()
    recovered = await tools.ha_get_entity()
    assert set(recovered["entity_info"]) == {home.lamp, home.fan}


async def test_only_the_entities_the_filter_keeps_are_named(
    hass: HomeAssistant, client: HomeAssistantClient, home: Home
) -> None:
    with observed(hass, WS_ENTITY_ENRICH) as frames:
        resp = await EntityTools(client).ha_get_entity(exposed_to="cloud.alexa")

    assert set(resp["exposed_entities"]) == {home.fan}
    assert resp["count"] == 1
    assert set(resp["entity_info"]) == {home.fan}
    assert [frame["entity_ids"] for frame in frames] == [[home.fan]]
