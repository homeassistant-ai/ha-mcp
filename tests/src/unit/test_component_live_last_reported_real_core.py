"""The component's other state readers serve the live ``last_reported`` (#3086).

An entity that reports an unchanged state moves ``last_reported`` on Core's live
``State`` only; Core's cached serialization keeps the first value it rendered
(home-assistant/core#181392). The system snapshot and ``call_action`` read states through the same serializer as
``ha_get_state``.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from pytest_homeassistant.typing import MockHAClientWebSocket

from ._component_core import ws_result

ENTITY_ID = "sensor.plug_power"


def _re_reported(hass: HomeAssistant) -> str:
    """Report ``0``, serialize it so Core caches the dict, then report ``0``
    again a minute later. Returns the live ``last_reported``."""
    hass.states.async_set(ENTITY_ID, "0", timestamp=1_800_000_000.0)
    first = hass.states.get(ENTITY_ID)
    assert first is not None
    first.as_dict()
    hass.states.async_set(ENTITY_ID, "0", timestamp=1_800_000_060.0)
    live = hass.states.get(ENTITY_ID)
    assert live is not None
    # Core's cached dict lags (core#181392). Once Core refreshes it, this fails
    # and the override in ``_state_as_dict`` can go.
    assert live.as_dict()["last_reported"] != live.last_reported.isoformat()
    return live.last_reported.isoformat()


@pytest.fixture
def noop(hass: HomeAssistant) -> None:
    """``test.noop``: a service that changes nothing."""

    async def handle(call: ServiceCall) -> None:
        return None

    hass.services.async_register(
        "test", "noop", handle, supports_response=SupportsResponse.NONE
    )


async def test_the_snapshot_serves_the_live_last_reported(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    live = _re_reported(hass)

    result = await ws_result(component_ws, "ha_mcp_tools/system_snapshot")

    (state,) = [s for s in result["states"] if s["entity_id"] == ENTITY_ID]
    assert state["last_reported"] == live


@pytest.mark.usefixtures("noop")
async def test_a_call_carries_the_live_last_reported(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    live = _re_reported(hass)

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/call_action",
        action="test.noop",
        target={"entity_id": ENTITY_ID},
        timeout=0,
    )

    (state,) = result["states"]
    assert state["last_reported"] == live
