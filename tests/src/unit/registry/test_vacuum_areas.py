"""A vacuum's rooms: ha_get_entity(include=["vacuum_segments"]) reads them and
ha_set_entity(vacuum_areas=...) maps areas to them, both with Core's own tools."""

from typing import Any

import pytest
from homeassistant.components.vacuum import (
    Segment,
    StateVacuumEntity,
    VacuumEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import DATA_INSTANCES
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from ha_mcp import config
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_entities import EntityTools

from .._backup_core import backup_settings as backup_settings
from .._backup_core import manage_backup
from .._core_llm_tools import before_2027_1, since_2027_1
from .._core_setup import add_test_entry
from .._llm_api_helpers import set_up_core_apis
from .._tool_errors import error_body, error_of
from ..backup._entity_backup_core import backup_dir, backup_files
from ._entity_tools_core import registry_entity, stored_entry


class _Vacuum(StateVacuumEntity):
    _attr_unique_id = "one"
    _attr_supported_features = VacuumEntityFeature.CLEAN_AREA

    async def async_get_segments(self) -> list[Segment]:
        return [Segment(id="1", name="Kitchen"), Segment(id="2", name="Hall")]


@pytest.fixture
async def vacuum(hass: HomeAssistant, core_registries: None) -> str:
    await set_up_core_apis(hass)
    entity = _Vacuum()
    setup_test_component_platform(hass, "vacuum", [entity], from_config_entry=True)
    for domain in ("frontend", "vacuum"):
        assert await async_setup_component(hass, domain, {})
    component = hass.data[DATA_INSTANCES]["vacuum"]
    assert await component.async_setup_entry(add_test_entry(hass))
    await hass.async_block_till_done()
    return str(entity.entity_id)


@pytest.fixture
def kitchen(area_registry: ar.AreaRegistry) -> str:
    return area_registry.async_create("Kitchen").id


@pytest.fixture
def tools(component_core_client: HomeAssistantClient) -> EntityTools:
    return EntityTools(component_core_client)


def _mapping(registry: er.EntityRegistry, entity_id: str) -> Any:
    options: dict[str, Any] = dict(stored_entry(registry, entity_id).options)
    return options.get("vacuum", {}).get("area_mapping")


@since_2027_1
async def test_the_rooms_and_the_areas_set_for_them_are_read_back(
    tools: EntityTools, vacuum: str, kitchen: str
) -> None:
    areas = [{"area_id": kitchen, "segment_ids": ["1"]}]

    written = await tools.ha_set_entity(entity_id=vacuum, vacuum_areas=areas)
    read = await tools.ha_get_entity(vacuum, include=["vacuum_segments"])

    assert written["entity_entry"]["options"]["vacuum"]["area_mapping"] == {
        kitchen: ["1"]
    }
    rooms = read["vacuum_segments"]
    assert [room["name"] for room in rooms["segments"]] == ["Kitchen", "Hall"]
    assert rooms["areas"] == areas


@since_2027_1
async def test_an_empty_list_clears_the_mapping(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    areas = [{"area_id": kitchen, "segment_ids": ["1"]}]
    await tools.ha_set_entity(entity_id=vacuum, vacuum_areas=areas)

    await tools.ha_set_entity(entity_id=vacuum, vacuum_areas=[])

    assert _mapping(entity_registry, vacuum) == {}


async def test_a_mapping_for_a_list_of_entities_is_refused(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    """A bulk update would drop it silently."""
    with pytest.raises(ToolError) as exc:
        await tools.ha_set_entity(
            [vacuum, "vacuum.other"],
            vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
        )

    assert "vacuum_areas" in error_of(exc)["message"]
    assert _mapping(entity_registry, vacuum) is None


@since_2027_1
async def test_a_room_the_vacuum_does_not_have_changes_nothing(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    with pytest.raises(ToolError) as exc:
        await tools.ha_set_entity(
            vacuum,
            name="Robot",
            vacuum_areas=[{"area_id": kitchen, "segment_ids": ["9"]}],
        )

    assert "9" in error_of(exc)["message"]
    assert stored_entry(entity_registry, vacuum).name is None
    assert _mapping(entity_registry, vacuum) is None


@since_2027_1
async def test_a_refused_rename_names_the_mapping_saved_before_it(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    """In the form Core stores, which ``options`` takes back."""
    registry_entity(entity_registry, "vacuum.taken")

    with pytest.raises(ToolError) as exc:
        await tools.ha_set_entity(
            vacuum,
            vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
            new_entity_id="vacuum.taken",
        )

    saved = error_body(exc)["options_succeeded"]["vacuum"]
    assert saved["area_mapping"] == {kitchen: ["1"]}


@since_2027_1
async def test_an_option_core_refuses_names_the_mapping_saved_before_it(
    tools: EntityTools, vacuum: str, kitchen: str
) -> None:
    """Core had stored the mapping when it refused the other option, and the
    error read as if nothing was written."""
    with pytest.raises(ToolError) as exc:
        await tools.ha_set_entity(
            vacuum,
            vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
            options={"sensor": {"display_precision": 2}},
        )

    saved = error_body(exc)["options_succeeded"]["vacuum"]
    assert saved["area_mapping"] == {kitchen: ["1"]}


@since_2027_1
async def test_options_for_the_same_domain_are_named_as_left_out(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    result = await tools.ha_set_entity(
        vacuum,
        vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
        options={"vacuum": {"area_mapping": {kitchen: ["2"]}}},
    )

    assert "options.vacuum ignored" in result["warnings"][0]
    assert _mapping(entity_registry, vacuum) == {kitchen: ["1"]}


@since_2027_1
@pytest.mark.parametrize("before", [None, {"hall": ["2"]}], ids=["unset", "set"])
async def test_the_backup_restores_the_mapping_there_was(
    hass: HomeAssistant,
    tools: EntityTools,
    component_core_client: HomeAssistantClient,
    backup_settings: config.Settings,
    vacuum: str,
    kitchen: str,
    entity_registry: er.EntityRegistry,
    before: dict[str, list[str]] | None,
) -> None:
    if before:
        entity_registry.async_update_entity_options(
            vacuum, "vacuum", {"area_mapping": before, "last_seen_segments": []}
        )
    await tools.ha_set_entity(
        entity_id=vacuum,
        vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
    )
    [backup] = backup_files(backup_dir(backup_settings))

    await manage_backup(
        component_core_client, scope="edits", action="restore", backup_name=backup
    )

    assert _mapping(entity_registry, vacuum) == before


@before_2027_1
async def test_an_older_core_writes_nothing_and_names_the_version_it_needs(
    tools: EntityTools, vacuum: str, kitchen: str, entity_registry: er.EntityRegistry
) -> None:
    with pytest.raises(ToolError) as exc:
        await tools.ha_set_entity(
            vacuum,
            name="Robot",
            vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}],
        )

    assert "2027.1" in error_of(exc)["message"]
    assert stored_entry(entity_registry, vacuum).name is None


async def test_without_the_component_nothing_is_written(
    core_client: HomeAssistantClient,
    vacuum: str,
    kitchen: str,
    entity_registry: er.EntityRegistry,
) -> None:
    with pytest.raises(ToolError) as exc:
        await EntityTools(core_client).ha_set_entity(
            vacuum, vacuum_areas=[{"area_id": kitchen, "segment_ids": ["1"]}]
        )

    assert error_of(exc)["code"] == "COMPONENT_NOT_INSTALLED"
    assert _mapping(entity_registry, vacuum) is None
