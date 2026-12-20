"""The overview's ai_insights and Home summaries are the installed frontend's own rules.

Core holds the states, services and registries; the installed frontend's
``canToggleDomain``, ``SENSOR_ENTITIES``, ``HOME_SUMMARIES_FILTERS`` and
``findFilteredEntities`` decide. Nothing of the frontend is written here.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import overview_insights
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools

from ._card_definitions_core import fresh_card_state as fresh_card_state

pytestmark = pytest.mark.usefixtures("fresh_card_state")


async def _overview(client: HomeAssistantClient, fields: list[str]) -> dict[str, Any]:
    tools = SearchTools(client, SmartSearchTools(client=client))
    return await tools.ha_get_overview(fields=fields)


async def _home(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
) -> None:
    """Lights, a blind, a person and a sensor, registered as Core keeps them."""
    assert await async_setup_component(hass, "light", {})
    kitchen = area_registry.async_create("Kitchen")
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id, identifiers={("test", "pendant")}
    )
    device_registry.async_update_device(device.id, area_id=kitchen.id)
    entity_registry.async_get_or_create(
        "light", "test", "pendant", suggested_object_id="pendant", device_id=device.id
    )
    entity_registry.async_get_or_create(
        "light",
        "test",
        "status",
        suggested_object_id="status",
        entity_category=EntityCategory.DIAGNOSTIC,
    )
    entity_registry.async_get_or_create(
        "light",
        "test",
        "spare",
        suggested_object_id="spare",
        hidden_by=er.RegistryEntryHider.USER,
    )
    for entity_id in ("light.pendant", "light.status", "light.spare"):
        hass.states.async_set(entity_id, "on")
    hass.states.async_set("cover.blind", "open", {"device_class": "blind"})
    hass.states.async_set("person.ann", "home")
    hass.states.async_set("sensor.temperature", "21")
    await hass.async_block_till_done()


async def test_ai_insights_are_the_frontends_rules(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """A domain whose services hold its on and off actions is controllable; the
    sensor domains are the frontend's list."""
    await _home(hass, area_registry, device_registry, entity_registry)

    insights = (await _overview(component_core_client, ["ai_insights"]))["ai_insights"]

    assert "light" in insights["controllable_devices"]
    assert "sensor" not in insights["controllable_devices"]
    assert insights["monitoring_sensors"] == ["sensor"]


async def test_home_summaries_are_the_entities_the_frontends_filters_select(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """A diagnostic or hidden light is left out; a summary the frontend fills
    from other data than the entities (alerts, energy) is not listed."""
    await _home(hass, area_registry, device_registry, entity_registry)

    summaries = (await _overview(component_core_client, ["home_summaries"]))[
        "home_summaries"
    ]

    assert summaries["light"] == ["light.pendant"]
    assert summaries["climate"] == ["cover.blind"]
    assert summaries["persons"] == ["person.ann"]
    assert "alerts" not in summaries
    assert "energy" not in summaries


async def test_a_frontend_without_the_rules_says_so(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that lacks one of the modules answers that it lacks it."""
    monkeypatch.setattr(
        overview_insights, "_SENSOR_ENTITIES_MARKER", '"no-such-domain"'
    )

    result = await _overview(component_core_client, ["ai_insights", "warnings"])

    assert "ai_insights" not in result
    assert result["warnings"] == [overview_insights.NOT_FOUND]
