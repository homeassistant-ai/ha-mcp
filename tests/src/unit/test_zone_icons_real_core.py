"""Zone and helper icons on a real ``hass``, through the server's own client.

The shared ``core_client`` fixture connects the server's client to the test
``hass``, so every reply, error and registry entry below is Core's own.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from homeassistant.components.device_tracker import ATTR_IN_ZONES
from homeassistant.components.zone.const import DATA_ZONE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools.websocket_api import async_register_commands
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_zones import ZoneTools

from ._tool_errors import error_of


@pytest.fixture
async def core_client(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """The shared ``core_client`` on a ``hass`` with zones and input_boolean."""
    # ``config`` serves the registry commands.
    for domain in ("config", "zone", "input_boolean"):
        assert await async_setup_component(hass, domain, {})
    return core_client


def _stored_zone(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    entity = er.async_get(hass).async_get(entity_id)
    assert entity is not None
    zones = hass.data[DATA_ZONE].storage_collection.async_items()
    return next(z for z in zones if z["id"] == entity.unique_id)


def _override(hass: HomeAssistant, entity_id: str) -> str | None:
    entity = er.async_get(hass).async_get(entity_id)
    assert entity is not None
    return entity.icon


def _name() -> str:
    """A fresh zone name: Core gives a removed zone's registry entry back to
    a zone created again under its id."""
    return f"Office {uuid.uuid4().hex[:8]}"


async def _create(tools: ZoneTools, **fields: Any) -> dict[str, Any]:
    return await tools.ha_set_zone(
        name=fields.pop("name", None) or _name(),
        latitude=52.5,
        longitude=13.4,
        wait=False,
        **fields,
    )


async def test_a_created_zone_keeps_its_icon_in_the_zone(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The Zones editor and the zone dialog show only the stored icon (#3001)."""
    tools = ZoneTools(core_client)
    created = await _create(tools, icon="mdi:briefcase")

    assert _stored_zone(hass, created["entity_id"])["icon"] == "mdi:briefcase"
    assert _override(hass, created["entity_id"]) is None
    zone = (await tools.ha_get_zone(zone_id=created["zone_id"]))["zone"]
    assert zone["icon"] == "mdi:briefcase"
    assert "entity_icon" not in zone


async def test_an_icon_added_by_update_is_stored(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    tools = ZoneTools(core_client)
    created = await _create(tools)

    await tools.ha_set_zone(zone_id=created["zone_id"], icon="mdi:school", wait=False)

    assert _stored_zone(hass, created["entity_id"])["icon"] == "mdi:school"
    assert _override(hass, created["entity_id"]) is None


async def test_an_empty_icon_is_refused_by_core(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's zone schema takes no empty icon, so a stored one cannot be
    cleared; nothing else in the call is written either."""
    tools = ZoneTools(core_client)
    created = await _create(tools, icon="mdi:school")
    before = _stored_zone(hass, created["entity_id"])

    with pytest.raises(ToolError) as exc_info:
        await tools.ha_set_zone(zone_id=created["zone_id"], icon="", radius=50)

    assert error_of(exc_info)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert _stored_zone(hass, created["entity_id"]) == before


async def test_an_override_does_not_read_as_a_stored_icon(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The zone's state shows the override as its icon; the Zones editor, and
    so ``icon``, has none for a zone stored without one."""
    tools = ZoneTools(core_client)
    created = await _create(tools)
    er.async_get(hass).async_update_entity(created["entity_id"], icon="mdi:map")
    await hass.async_block_till_done()

    zone = (await tools.ha_get_zone(zone_id=created["zone_id"]))["zone"]

    assert "icon" not in zone
    assert zone["entity_icon"] == "mdi:map"


async def test_an_override_is_named_apart_from_the_stored_icon(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """An override older versions left in the registry hides a changed stored
    icon on the map: the update names it, and ha_get_zone shows both."""
    tools = ZoneTools(core_client)
    created = await _create(tools, icon="mdi:briefcase")
    er.async_get(hass).async_update_entity(created["entity_id"], icon="mdi:map")

    result = await tools.ha_set_zone(
        zone_id=created["zone_id"], icon="mdi:school", wait=False
    )

    assert result["zone_data"]["icon"] == "mdi:school"
    assert any("mdi:map" in w and "ha_set_entity" in w for w in result["warnings"])
    zone = (await tools.ha_get_zone(zone_id=created["zone_id"]))["zone"]
    assert (zone["icon"], zone["entity_icon"]) == ("mdi:school", "mdi:map")


async def test_a_recreated_zone_names_its_restored_override(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core gives a zone created again under a removed zone's id that zone's
    registry entry back, icon override included."""
    tools = ZoneTools(core_client)
    name = _name()
    created = await _create(tools, name=name, icon="mdi:briefcase")
    er.async_get(hass).async_update_entity(created["entity_id"], icon="mdi:map")
    await tools.ha_remove_zone(zone_id=created["zone_id"], wait=False)

    again = await _create(tools, name=name, icon="mdi:school")

    assert any("mdi:map" in w for w in again.get("warnings", []))


async def test_every_zone_row_has_the_same_shape(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A stored zone lists who is in it like the home zone does: a row's
    shape must not depend on where the zone is defined."""
    tools = ZoneTools(core_client)
    # An icon, like the home zone's: a zone without one has no icon key.
    created = await _create(tools, icon="mdi:briefcase")
    hass.states.async_set(
        "device_tracker.phone", "Office", {ATTR_IN_ZONES: [created["entity_id"]]}
    )
    await hass.async_block_till_done()

    rows = {z["entity_id"]: z for z in (await tools.ha_get_zone())["zones"]}

    stored, home = rows[created["entity_id"]], rows["zone.home"]
    assert stored["device_trackers"] == ["device_tracker.phone"]
    assert set(stored) == set(home)


async def test_a_zone_row_carries_the_zone_state_core_serves(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Who is in a zone and how many are there is the zone entity's state:
    every attribute Core puts on it reaches the caller."""
    tools = ZoneTools(core_client)
    created = await _create(tools)
    hass.states.async_set(
        "person.pat", "Office", {ATTR_IN_ZONES: [created["entity_id"]]}
    )
    await hass.async_block_till_done()
    state = hass.states.get(created["entity_id"])
    assert state is not None

    rows = {z["entity_id"]: z for z in (await tools.ha_get_zone())["zones"]}

    row = rows[created["entity_id"]]
    assert row["state"] == state.state
    assert set(state.attributes) <= set(row)


async def test_core_names_a_missing_coordinate(
    core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(ToolError) as exc_info:
        await ZoneTools(core_client).ha_set_zone(
            name=_name(), longitude=13.4, wait=False
        )

    # Core's own zone/create message, not a copy of its required fields.
    assert "required key not provided" in str(exc_info.value)
    assert "latitude" in str(exc_info.value)


async def test_a_helper_icon_update_sets_no_registry_override(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The helper settings tab writes the icon to the stored item only; an
    override would hide every later change made there."""
    async_register_commands(hass)  # the component, which reads Core's schemas
    tools = HelperConfigTools(core_client)
    created = await tools.ha_config_set_helper(
        helper_type="input_boolean",
        name=f"Lamp {uuid.uuid4().hex[:8]}",
        icon="mdi:lamp",
        wait=False,
    )
    entity_id = created["entity_id"]

    await tools.ha_config_set_helper(
        helper_type="input_boolean", helper_id=entity_id, icon="mdi:star", wait=False
    )

    assert _override(hass, entity_id) is None
    state = hass.states.get(entity_id)
    assert state is not None and state.attributes["icon"] == "mdi:star"
