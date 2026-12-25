"""Enforce mode and ``ha_call_service``: what a call reaches without naming it.

The inbound scan refuses an argument that names a hidden entity. A label
names none, so the call itself must leave it alone.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_scenes import ConfigSceneTools
from ha_mcp.tools.tools_service import ServiceTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig

from .._config_dir_yaml import setup_scenes
from .._switched_states import Devices, set_up_call_action, set_up_devices
from ._visibility_core import enforce_hiding, error_code


@pytest.fixture(autouse=True)
async def _call_action(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)
    # Core's registry lists, which the hidden set is worked out from.
    assert await async_setup_component(hass, "config", {})


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    devices = await set_up_devices(hass, {"light.seen": "off", "light.kept": "off"})
    label = lr.async_get(hass).async_create("Upstairs")
    for entity_id in ("light.seen", "light.kept"):
        er.async_get(hass).async_update_entity(entity_id, labels={label.label_id})
    return devices


async def test_a_label_does_not_reach_its_hidden_entity(
    component_core_client: HomeAssistantClient,
    devices: Devices,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    enforce_hiding(set_config, "light.kept")

    reply = await ServiceTools(component_core_client).ha_call_service(
        domain="light", service="turn_on", target={"label_id": "upstairs"}
    )

    assert devices.targets() == ["light.seen"]
    assert "light.kept" not in str(reply)


async def test_a_group_with_a_hidden_member_is_not_reported_missing_after_its_call(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    """Its state lists the hidden member, so the reply cannot carry it."""
    devices = await set_up_devices(
        hass,
        {"light.room": "on", "light.kept": "on"},
        members={"light.room": ["light.kept"]},
    )
    enforce_hiding(set_config, "light.kept")

    reply = await ServiceTools(component_core_client).ha_call_service(
        domain="light", service="turn_off", entity_id="light.room"
    )

    assert reply["success"] is True
    assert devices.targets() == ["light.room"]
    assert "light.kept" not in str(reply)


async def test_a_filter_that_cannot_be_read_stops_the_call(
    component_core_client: HomeAssistantClient,
    devices: Devices,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unreadable(_: Any) -> VisibilityConfig:
        raise ValueError("entity_visibility.json is not valid JSON")

    monkeypatch.setattr(resolver, "load_visibility_config", unreadable)

    with pytest.raises(ToolError) as exc:
        await ServiceTools(component_core_client).ha_call_service(
            domain="light", service="turn_on", target={"label_id": "upstairs"}
        )

    assert error_code(exc) == "ENTITY_VISIBILITY_ENFORCED"
    assert devices.calls == []


async def test_a_hidden_scene_is_not_reported_as_activated(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    """Its storage key does not name the hidden entity, so the inbound scan
    lets the call through and the action leaves the scene out."""
    await setup_scenes(
        hass, [{"id": "key_a", "name": "Kept", "entities": {"light.x": "on"}}]
    )
    enforce_hiding(set_config, "scene.kept")

    with pytest.raises(ToolError) as exc:
        await ConfigSceneTools(component_core_client).ha_config_set_scene(
            scene_id="key_a", activate=True
        )

    assert error_code(exc) == "ENTITY_NOT_FOUND"
