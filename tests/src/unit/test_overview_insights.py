"""The overview's ai_insights and Home summaries are the installed frontend's own rules.

Core holds the states, services and registries; the installed frontend's
``canToggleDomain``, ``SENSOR_ENTITIES``, ``HOME_SUMMARIES_FILTERS`` and
``findFilteredEntities`` decide. Nothing of the frontend is written here.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import card_definitions, overview_insights
from custom_components.ha_mcp_tools.frontend_build import FrontendBuild
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import save_visibility_config

from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._client_spies import sent_commands
from ._component_frames import pooled

pytestmark = pytest.mark.usefixtures("fresh_card_state")


async def _overview(
    client: HomeAssistantClient, fields: list[str] | None, **kwargs: Any
) -> dict[str, Any]:
    tools = SearchTools(client, SmartSearchTools(client=client))
    return await tools.ha_get_overview(fields=fields, **kwargs)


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

    assert summaries["light"] == {"count": 1, "entity_ids": ["light.pendant"]}
    assert summaries["climate"] == {"count": 1, "entity_ids": ["cover.blind"]}
    assert summaries["persons"] == {"count": 1, "entity_ids": ["person.ann"]}
    assert "alerts" not in summaries
    assert "energy" not in summaries


async def test_the_whole_overview_asks_the_component_once(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """The overview with its entity data carries both keys, from one command."""
    await _home(hass, area_registry, device_registry, entity_registry)

    with sent_commands(await pooled(component_core_client)) as spy:
        result = await _overview(component_core_client, None)

    sent = [call.args[0] for call in spy.call_args_list]
    assert sent.count(overview_insights.WS_OVERVIEW_INSIGHTS) == 1
    assert result["ai_insights"]["monitoring_sensors"] == ["sensor"]
    assert result["home_summaries"]["persons"]["entity_ids"] == ["person.ann"]


async def test_a_summary_lists_as_many_entities_as_a_domain(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """The overview's entity cap stops each summary's entity_ids; count is all."""
    await _home(hass, area_registry, device_registry, entity_registry)
    hass.states.async_set("person.bob", "away")

    result = await _overview(
        component_core_client, ["home_summaries"], max_entities_per_domain=1
    )

    persons = result["home_summaries"]["persons"]
    assert persons["count"] == 2
    assert len(persons["entity_ids"]) == 1


async def test_an_entity_the_visibility_filter_hides_is_left_out(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The summaries are the frontend's answer on the entities the server shows."""
    await _home(hass, area_registry, device_registry, entity_registry)
    save_visibility_config(
        tmp_path, VisibilityConfig(enabled=True, deny_entity_ids=["light.pendant"])
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)

    result = await _overview(component_core_client, ["home_summaries"])

    assert result["home_summaries"]["light"] == {"count": 0, "entity_ids": []}
    assert result["home_summaries"]["persons"]["entity_ids"] == ["person.ann"]


async def test_a_frontend_without_the_rules_says_so(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that lacks the modules answers that it lacks them."""
    monkeypatch.setattr(FrontendBuild, "module_containing", lambda self, *m: None)

    result = await _overview(component_core_client, ["ai_insights", "warnings"])

    assert "ai_insights" not in result
    assert result["warnings"] == [overview_insights.NOT_FOUND]


async def test_a_frontend_still_indexed_leaves_the_rest_of_the_overview(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The component's error is a warning; the other keys are still served."""
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )

    result = await _overview(
        component_core_client, ["ai_insights", "system_info", "warnings"]
    )

    assert "ai_insights" not in result
    assert result["system_info"]["base_url"] == component_core_client.base_url
    assert any("still being indexed" in w for w in result["warnings"])
