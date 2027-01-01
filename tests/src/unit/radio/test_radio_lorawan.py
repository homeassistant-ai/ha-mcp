"""``ha_manage_radio`` for LoRaWAN: an integration without a config entry, whose
devices come from the network servers connected to it."""

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_radio import RadioTools


async def test_the_listing_and_its_command_need_no_config_entry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    for domain in ("config", "lorawan"):
        assert await async_setup_component(hass, domain, {})
    radio = RadioTools(component_core_client)

    listing = await radio.ha_manage_radio(radio="lorawan")
    devices = await radio.ha_manage_radio(
        radio="lorawan", command="lorawan/devices/list"
    )

    assert "lorawan/devices/list" in [
        row["command"] for row in listing["commands"]["lorawan"]
    ]
    assert listing["entries"] == {"lorawan": []}
    assert devices["result"] == {"devices": [], "connections": []}
