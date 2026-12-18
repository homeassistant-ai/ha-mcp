"""An update's blank name goes to Core, which judges it (#2632)."""

from homeassistant.components.zone.const import DATA_ZONE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_helpers import HelperConfigTools
from ha_mcp.tools.tools_zones import ZoneTools


async def test_a_blank_zone_name_is_stored_as_cores_zone_schema_takes_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's zone schema takes any string as a name; the tool must not
    refuse one on Core's behalf."""
    # ``config`` serves the registry commands.
    for domain in ("config", "zone"):
        assert await async_setup_component(hass, domain, {})
    created = await ZoneTools(core_client).ha_set_zone(
        name="Home Office", latitude=52.5, longitude=13.4, wait=False
    )
    entity_id = created["entity_id"]
    entry = er.async_get(hass).async_get(entity_id)
    assert entry is not None

    await HelperConfigTools(core_client).ha_config_set_helper(
        helper_type="zone",
        helper_id=entity_id,
        config={"name": "  "},
        wait=False,
    )

    zones = hass.data[DATA_ZONE].storage_collection.async_items()
    stored = next(z for z in zones if z["id"] == entry.unique_id)
    assert stored["name"] == "  "
