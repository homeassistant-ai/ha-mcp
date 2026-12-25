"""Enforce mode and ``ha_call_assist``: what a call reaches without its ID."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_call_assist import CallAssistTools
from ha_mcp.visibility.model import VisibilityConfig

from .._switched_states import (
    Devices,
    set_up_call_action,
    set_up_devices,
    set_up_exposed,
)
from .._tool_errors import rejected_call_body
from ._visibility_core import enforce_hiding


@pytest.fixture(autouse=True)
async def _assist(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)
    for domain in ("intent", "conversation", "config"):
        assert await async_setup_component(hass, domain, {})


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_exposed(hass, {"light.seen": "off", "light.kept": "off"})


async def test_a_hidden_light_is_left_out_unmentioned(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    er.async_get(hass).async_update_entity("light.kept", name="Night lamp")
    enforce_hiding(set_config, "light.kept")
    tool = CallAssistTools(component_core_client)

    reply = await tool.ha_call_assist("intent__HassTurnOn", {"domain": ["light"]})
    by_name = await rejected_call_body(
        tool.ha_call_assist("intent__HassTurnOn", {"name": "Night lamp"})
    )

    assert devices.targets() == ["light.seen"]
    assert "kept" not in str(reply)
    assert by_name["ha_error"]["no_match_reason"] == "NAME"
    assert "light.kept" not in str(by_name)


async def test_the_listing_does_not_tell_of_a_hidden_device_type(
    component_core_client: HomeAssistantClient,
    devices: Devices,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    enforce_hiding(set_config, "light.seen", "light.kept")

    listing = await CallAssistTools(component_core_client).ha_call_assist()

    assert "light__HassLightSet" not in {tool["name"] for tool in listing["tools"]}


async def test_a_named_groups_state_does_not_show_its_hidden_member(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    """The group acts on all its members and lists them in its state."""
    devices = await set_up_devices(
        hass,
        {"light.room": "off", "light.kept": "off"},
        members={"light.room": ["light.kept"]},
    )
    async_expose_entity(hass, "conversation", "light.room", True)
    enforce_hiding(set_config, "light.kept")

    reply = await CallAssistTools(component_core_client).ha_call_assist(
        "intent__HassTurnOn", {"name": "light.room"}
    )

    assert devices.targets() == ["light.room"]
    assert "light.kept" not in str(reply)
