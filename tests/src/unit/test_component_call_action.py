"""The component's ``ha_mcp_tools/call_action`` bridge on real Core.

It calls Core's own ``homeassistant__call_action`` tool in process with the
caller's context and returns Core's answer plus the context id.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import HomeAssistant, ServiceResponse, SupportsResponse

from ._component_core import ws_call, ws_result
from ._llm_api_helpers import set_up_core_apis
from ._switched_states import Devices, set_up_devices


@pytest.fixture
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.mark.usefixtures("core_apis")
async def test_call_action_dispatches_through_core_and_returns_context(
    hass: HomeAssistant, component_ws: Any
) -> None:
    devices: Devices = await set_up_devices(hass, {"light.kitchen": "on"})
    events: list[Any] = []
    hass.bus.async_listen(EVENT_CALL_SERVICE, events.append)

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/call_action",
        action="light.turn_on",
        target={"entity_id": "light.kitchen"},
        data={"brightness": 120},
    )

    assert result["ok"] is True
    assert result["answer"] == {"success": True}
    assert result["context_id"]
    assert devices.targets() == ["light.kitchen"]
    assert devices.calls[0].data == {"brightness": 120}
    assert any(event.context.id == result["context_id"] for event in events), [
        (e.context.as_dict(), result["context_id"]) for e in events
    ]


@pytest.mark.usefixtures("core_apis")
async def test_call_action_returns_a_service_response_whole(
    hass: HomeAssistant, component_ws: Any
) -> None:
    async def echo(call: Any) -> ServiceResponse:
        return {"echo": call.data}

    hass.services.async_register(
        "test", "echo", echo, supports_response=SupportsResponse.OPTIONAL
    )

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/call_action",
        action="test.echo",
        data={"value": "hi"},
    )

    assert result["ok"] is True
    assert result["answer"] == {"response": {"echo": {"value": "hi"}}}
    assert result["context_id"]


@pytest.mark.usefixtures("core_apis")
async def test_call_action_returns_core_error_whole(
    hass: HomeAssistant, component_ws: Any
) -> None:
    hass.states.async_set("light.dimmable", "on")

    result = await ws_result(
        component_ws,
        "ha_mcp_tools/call_action",
        action="light.set_brightness_that_does_not_exist",
        target={"entity_id": "light.dimmable"},
    )

    assert result["ok"] is False
    assert result["context_id"]
    assert "error" in result["answer"] or "error_text" in result["answer"]


@pytest.mark.usefixtures("core_apis")
async def test_call_action_refuses_the_component_domain(
    component_ws: Any,
) -> None:
    reply = await ws_call(
        component_ws,
        "ha_mcp_tools/call_action",
        action="ha_mcp_tools.get_caller_token",
    )

    assert reply["success"] is False
    assert "ha_mcp_tools" in str(reply.get("error", ""))


@pytest.mark.usefixtures("core_apis")
async def test_call_action_requires_an_admin(
    component_ws_read_only: Any,
) -> None:
    reply = await ws_call(
        component_ws_read_only,
        "ha_mcp_tools/call_action",
        action="light.turn_on",
    )

    assert reply["success"] is False
    assert reply["error"]["code"] == "unauthorized"
