"""The withdrawn config_get command stays absent from the real command surface."""

from homeassistant.core import HomeAssistant
from pytest_homeassistant.typing import MockHAClientWebSocket

from ._component_core import ws_call


async def test_config_get_is_not_registered(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    reply = await ws_call(
        component_ws, "ha_mcp_tools/config_get", entity_id="automation.old"
    )
    assert reply["success"] is False
    assert reply["error"]["code"] == "unknown_command"
