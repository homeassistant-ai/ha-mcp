"""The overview's ai_insights and Home summaries, from the installed frontend.

Core holds the states, services and registries; the installed frontend's
``canToggleDomain``, ``SENSOR_ENTITIES``, ``HOME_SUMMARIES_FILTERS``,
``findFilteredEntities`` and ``filterGroupsWithListedMembers`` decide. Nothing of
the frontend is written here.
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
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import VISIBILITY_FILENAME, save_visibility_config
from ha_mcp.visibility.resolver import VISIBILITY_UNLOADED_WARNING

from .._card_definitions_core import CardIndex
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._client_spies import sent_commands
from .._component_frames import pooled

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


async def test_a_light_group_is_not_counted_beside_its_members(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """As on the dashboard's Lights card; a group of lights that are not listed
    stays."""
    hass.states.async_set("light.one", "on")
    hass.states.async_set("light.two", "on")
    hass.states.async_set("light.both", "on", {"entity_id": ["light.one", "light.two"]})
    hass.states.async_set("light.away", "on", {"entity_id": ["light.unknown"]})

    result = await _overview(component_core_client, ["home_summaries"])

    light = result["home_summaries"]["light"]
    assert light["count"] == 3
    assert set(light["entity_ids"]) == {"light.one", "light.two", "light.away"}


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
    assert sent.count("ha_mcp_tools/overview_insights") == 1
    assert result["ai_insights"]["monitoring_sensors"] == ["sensor"]
    assert result["home_summaries"]["persons"]["entity_ids"] == ["person.ann"]


# The fields= keys alone take the independent collectors; None the entity path.
_ROUTES = pytest.mark.parametrize(
    "fields",
    [["ai_insights", "home_summaries"], None],
    ids=["fields", "whole-overview"],
)


@_ROUTES
@pytest.mark.parametrize(("cap", "listed"), [(1, 1), (0, 2)], ids=["one", "uncapped"])
async def test_a_summary_lists_as_many_entities_as_a_domain(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
    fields: list[str] | None,
    cap: int,
    listed: int,
) -> None:
    """The overview's entity cap stops each summary's entity_ids, 0 lifts it;
    count is all."""
    await _home(hass, area_registry, device_registry, entity_registry)
    hass.states.async_set("person.bob", "away")

    result = await _overview(component_core_client, fields, max_entities_per_domain=cap)

    persons = result["home_summaries"]["persons"]
    assert persons["count"] == 2
    assert len(persons["entity_ids"]) == listed


@_ROUTES
async def test_the_domains_filter_narrows_ai_insights(
    hass: HomeAssistant,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
    fields: list[str] | None,
) -> None:
    """``ai_insights`` names only the requested domains; a home summary can
    span several domains, so it stays the frontend's whole answer."""
    await _home(hass, area_registry, device_registry, entity_registry)

    lights = await _overview(component_core_client, fields, domains=[" Light "])
    sensors = await _overview(component_core_client, fields, domains=["sensor"])

    assert lights["ai_insights"] == {
        "controllable_devices": ["light"],
        "monitoring_sensors": [],
    }
    assert sensors["ai_insights"] == {
        "controllable_devices": [],
        "monitoring_sensors": ["sensor"],
    }
    assert lights["home_summaries"] == sensors["home_summaries"]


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


async def test_an_entity_added_while_the_frontend_loads_is_filtered_too(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The filter applies to the entities as they are when the rules run."""
    hass.states.async_set("person.ann", "home")
    save_visibility_config(
        tmp_path, VisibilityConfig(enabled=True, allow_entity_ids=["person.ann"])
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)
    load = card_definitions.async_frontend_build

    async def load_while_bob_arrives(
        hass: HomeAssistant,
    ) -> card_definitions.CardDefinitions:
        hass.states.async_set("person.bob", "home")
        return await load(hass)

    monkeypatch.setattr(
        card_definitions, "async_frontend_build", load_while_bob_arrives
    )

    result = await _overview(component_core_client, ["home_summaries"])

    assert result["home_summaries"]["persons"]["entity_ids"] == ["person.ann"]


@_ROUTES
async def test_an_unloadable_visibility_config_is_said_once(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fields: list[str] | None,
) -> None:
    """The summaries are read without the filter, and the warning says so once
    though the entity listing says it too."""
    (tmp_path / VISIBILITY_FILENAME).write_text("{ not json", encoding="utf-8")
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)

    result = await _overview(component_core_client, fields)

    assert "home_summaries" in result
    said = [w for w in result["warnings"] if "visibility config" in w]
    assert said == [VISIBILITY_UNLOADED_WARNING]


@_ROUTES
async def test_a_degraded_visibility_filter_is_said_once(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fields: list[str] | None,
) -> None:
    """The component's warning for a filter dimension it could not apply."""
    save_visibility_config(
        tmp_path, VisibilityConfig(enabled=True, exclude_categories=["bogus"])
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)

    result = await _overview(component_core_client, fields)

    assert "home_summaries" in result
    assert len([w for w in result["warnings"] if "bogus" in w]) == 1


async def test_a_frontend_without_the_rules_says_so(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    search_definitions: card_definitions.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A build that lacks the modules answers that it lacks them."""
    monkeypatch.setattr(search_definitions, "shared_page", None)
    monkeypatch.setattr(FrontendBuild, "module_at", lambda self, source: None)

    result = await _overview(component_core_client, ["ai_insights", "warnings"])

    assert "ai_insights" not in result
    assert result["warnings"] == [overview_insights.NOT_FOUND]


async def test_a_rule_its_file_does_not_export_is_not_guessed(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    search_definitions: card_definitions.CardDefinitions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No export of the file answers as the rule does, so none is run."""
    monkeypatch.setattr(search_definitions, "shared_page", None)
    monkeypatch.setitem(overview_insights.SOURCES, "can_toggle", "src/data/group.ts")

    result = await _overview(component_core_client, ["ai_insights", "warnings"])

    assert "ai_insights" not in result
    assert result["warnings"] == [overview_insights.NOT_FOUND]


async def test_a_filter_warning_stays_when_the_rules_are_missing(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    search_definitions: card_definitions.CardDefinitions,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The component's visibility warning is kept beside its unavailable answer."""
    save_visibility_config(
        tmp_path, VisibilityConfig(enabled=True, exclude_categories=["bogus"])
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(search_definitions, "shared_page", None)
    monkeypatch.setattr(FrontendBuild, "module_at", lambda self, source: None)

    # home_summaries alone skips the entity listing, which says the same.
    result = await _overview(component_core_client, ["home_summaries"])

    assert "home_summaries" not in result
    assert overview_insights.NOT_FOUND in result["warnings"]
    assert len([w for w in result["warnings"] if "bogus" in w]) == 1


@_ROUTES
async def test_a_frontend_still_indexed_is_the_tools_error(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    fields: list[str] | None,
) -> None:
    """A component that fails is not answered as success without the keys."""
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )

    with pytest.raises(ToolError, match="Timeout"):
        await _overview(component_core_client, fields)


async def test_a_frontend_that_cannot_be_indexed_says_so(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    card_index: CardIndex,
) -> None:
    """A failed build is not reported as one still being indexed."""
    card_index.frontend.unreadable()

    with pytest.raises(ToolError, match="frontend files cannot be read"):
        await _overview(component_core_client, ["ai_insights"])
