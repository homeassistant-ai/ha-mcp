"""ha_call_service takes Home Assistant's target block (#2632, step 1).

``target`` is the shape the WebSocket ``call_service`` takes. Only
``target.entity_id`` can reach today's REST dispatch, so the other four members
are refused with a message that names the WebSocket path instead of being
dropped. The top-level ``entity_id`` parameter keeps winning over
``target.entity_id``, the rule that already applies to ``entity_id`` in
``data``.

Every service below is registered on the real ``hass``, so the payload the
tests read is the one Core actually received.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_service import ServiceTools

from ._tool_errors import error_body


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(core_client, None)


def _register_recorder(hass: HomeAssistant, calls: list[dict[str, Any]]) -> None:
    """``test.record``: keep the call's data and change no state.

    A service name outside ``_STATE_CHANGING_SERVICES`` keeps the call on the
    REST path with no confirmation wait, so ``calls`` holds the exact payload.
    """

    async def record(call: ServiceCall) -> None:
        calls.append(dict(call.data))

    hass.services.async_register("test", "record", record)


async def rejection(tools: ServiceTools, **kwargs: Any) -> dict[str, Any]:
    """The structured body of an ``ha_call_service`` call that is refused."""
    with pytest.raises(ToolError) as excinfo:
        await tools.ha_call_service(**kwargs)
    return error_body(excinfo)


class TestTargetReachesTheService:
    async def test_target_entity_id_is_the_dispatched_target(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        result = await tools.ha_call_service(
            "test", "record", target={"entity_id": "test.x"}
        )

        assert result["success"] is True
        assert result["entity_id"] == "test.x"
        assert calls == [{"entity_id": "test.x"}]

    async def test_entity_id_parameter_wins_over_target(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test",
            "record",
            entity_id="test.winner",
            target={"entity_id": "test.loser"},
        )

        assert calls == [{"entity_id": "test.winner"}]

    async def test_target_list_is_joined_the_way_the_parameter_is(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test", "record", target={"entity_id": ["test.a", "test.b"]}
        )

        assert calls == [{"entity_id": "test.a,test.b"}]

    async def test_target_and_data_together_reach_core(
        self, tools: ServiceTools, hass: HomeAssistant
    ) -> None:
        calls: list[dict[str, Any]] = []
        _register_recorder(hass, calls)

        await tools.ha_call_service(
            "test",
            "record",
            target={"entity_id": "test.x"},
            data={"mode": "fast"},
        )

        assert calls == [{"mode": "fast", "entity_id": "test.x"}]


class TestTargetRefusals:
    async def test_empty_target_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(tools, domain="test", service="record", target={})

        assert error["parameter"] == "target"
        assert "target is empty" in error["error"]["message"]

    async def test_empty_entity_id_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={"entity_id": ""}
        )

        assert error["parameter"] == "target"
        assert "target.entity_id is empty" in error["error"]["message"]

    @pytest.mark.parametrize("member", ["device_id", "area_id", "floor_id", "label_id"])
    async def test_scope_member_is_refused_until_the_ws_path(
        self, tools: ServiceTools, member: str
    ) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={member: "x"}
        )

        assert error["parameter"] == "target"
        message = error["error"]["message"]
        assert f"target.{member} cannot be dispatched yet" in message
        assert "#2632" in message

    async def test_unknown_member_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools,
            domain="test",
            service="record",
            target={"entitiy_id": "test.x"},
        )

        assert error["parameter"] == "target"
        assert "target does not take entitiy_id" in error["error"]["message"]

    async def test_non_string_entity_id_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools, domain="test", service="record", target={"entity_id": 7}
        )

        assert error["parameter"] == "target"
        message = error["error"]["message"]
        assert "must be a string or a list of strings" in message

    async def test_target_with_ws_command_is_refused(self, tools: ServiceTools) -> None:
        error = await rejection(
            tools,
            ws_command="repairs/list_issues",
            target={"entity_id": "test.x"},
        )

        message = error["error"]["message"]
        assert "target" in message
        assert "must be omitted when ws_command is set" in message

    async def test_target_on_a_call_without_domain_is_refused(
        self, tools: ServiceTools
    ) -> None:
        error = await rejection(tools, target={"entity_id": "test.x"})

        assert "domain and service are required" in error["error"]["message"]
