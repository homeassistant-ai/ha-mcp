"""A climate operation from ``control_device_smart`` is confirmed by the state
Core reports for the thermostat: its HVAC mode is the entity's state, and no
attribute carries it.

The service call goes through the server's own client to a real ``hass`` and
Core's ``climate`` integration (``_switched_states``). Each ``state_changed``
Core fires is handed to the operation manager as it fires, which is what the
server's listener does.
"""

import pytest
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.utils.operation_manager import (
    OperationStatus,
    get_operation_manager,
    update_pending_operations,
)

from ._operations import operations_without_listener as operations_without_listener
from ._switched_states import set_up_devices


@pytest.mark.asyncio
async def test_a_mode_and_temperature_change_completes_the_operation(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    manager = get_operation_manager()
    await set_up_devices(hass, {"climate.living_room": "heat"})

    @callback
    def _on_change(event: Event[EventStateChangedData]) -> None:
        state = event.data["new_state"]
        if state is not None:
            update_pending_operations(state.entity_id, dict(state.as_dict()))

    hass.bus.async_listen(EVENT_STATE_CHANGED, _on_change)

    tools = DeviceControlTools(client=core_client)
    result = await tools.control_device_smart(
        entity_id="climate.living_room",
        action="set",
        parameters={"hvac_mode": "heat", "temperature": 21},
        validate_first=False,
    )
    await hass.async_block_till_done()

    state = hass.states.get("climate.living_room")
    assert state is not None
    assert (state.state, state.attributes["temperature"]) == ("heat", 21)
    assert manager.operations[result["operation_id"]].status == (
        OperationStatus.COMPLETED
    )
