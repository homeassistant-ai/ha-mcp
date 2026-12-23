"""``ha_mcp_tools/call_service`` contract on a real Home Assistant Core.

The command fires one blocking service call and reports the real state
transition of its ``entity_ids``. The target is a state set in Core and the
service is the test's own ``test.*`` service, which changes that state as a
device would.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from homeassistant.const import EVENT_CALL_SERVICE, EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant, ServiceCall
from pytest_homeassistant.common import MockConfigEntry, async_capture_events
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools.config_flow import HaMcpToolsConfigFlow
from custom_components.ha_mcp_tools.const import DOMAIN, TOOLS_ENTRY_TITLE

from ._component_core import ws_call, ws_result

# One dispatch as the service saw it: its data, and how many state_changed
# listeners Core had while it ran.
Dispatch = tuple[dict[str, Any], int]


def _state_listeners(hass: HomeAssistant) -> int:
    return hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0)


def _device_service(
    hass: HomeAssistant, service: str, device: Callable[[], object] | None = None
) -> list[Dispatch]:
    """``test.<service>``: records each dispatch, then lets ``device`` react."""
    dispatches: list[Dispatch] = []

    async def handle(call: ServiceCall) -> None:
        dispatches.append((dict(call.data), _state_listeners(hass)))
        if device is not None:
            device()

    hass.services.async_register("test", service, handle)
    return dispatches


async def test_an_already_on_target_beside_a_missing_one_does_not_wait(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The command takes several targets from any WebSocket caller. The one
    already at its expected state confirms at once and the missing one is not
    waited on, so the call returns long before its timeout."""
    hass.states.async_set("light.a", "on")
    dispatches = _device_service(hass, "turn_on")
    listening = _state_listeners(hass)

    start = time.monotonic()
    result = await ws_result(
        component_ws,
        "ha_mcp_tools/call_service",
        domain="test",
        service="turn_on",
        entity_ids=["light.a", "light.missing"],
        wait=True,
        timeout=5.0,
        expected_state="on",
    )
    elapsed = time.monotonic() - start

    assert elapsed < 1.0
    assert (result["dispatched"], result["confirmed"], result["partial"]) == (
        True,
        False,
        True,
    )
    old = {t["entity_id"]: t["old_state"] for t in result["transitions"]}
    assert old["light.a"]["state"] == "on"
    assert old["light.missing"] is None
    assert [seen for _, seen in dispatches] == [listening + 1]


async def test_the_component_itself_refuses_its_own_domain(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The block that holds for any caller of the command, not only the server:
    ``get_caller_token`` exists, and is never run."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=TOOLS_ENTRY_TITLE,
        version=HaMcpToolsConfigFlow.VERSION,
        minor_version=HaMcpToolsConfigFlow.MINOR_VERSION,
        data={},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.services.has_service(DOMAIN, "get_caller_token")
    events = async_capture_events(hass, EVENT_CALL_SERVICE)

    reply = await ws_call(
        component_ws,
        "ha_mcp_tools/call_service",
        domain=DOMAIN,
        service="get_caller_token",
    )

    assert reply["success"] is False
    assert "not callable" in reply["error"]["message"]
    assert events == []
