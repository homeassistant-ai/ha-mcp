"""``ha_call_service`` takes an ``operations`` batch (#2632).

The batch is the one ``ha_bulk_control`` operations mode has always taken: each
row names an entity and an action, a row that fails validation is reported
beside the rows that ran, and a batch in which every row fails stops before any
dispatch. A batch that targets a group together with one of its own members
fails closed.

The rows reach the component's ``ha_mcp_tools/bulk_call_service`` frame when
the component advertises it and one service call per row otherwise. These tests
run the latter, on a real ``hass``: the lights are devices below Core's own
``light`` integration, so every call and every state is Core's.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools, register_service_tools

from ._command_faults import received
from ._operations import operations_without_listener as operations_without_listener
from ._switched_states import Devices, set_up_devices
from ._tool_errors import rejected_call_body

BULK = "ha_mcp_tools/bulk_call_service"


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_devices(hass, {"light.kitchen": "on", "light.hall": "on"})


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(core_client, DeviceControlTools(core_client))


def _off(*entity_ids: str) -> list[dict[str, Any]]:
    return [{"entity_id": entity_id, "action": "off"} for entity_id in entity_ids]


# --- every row reaches its entity --------------------------------------------


class TestTheBatchReachesTheDevices:
    async def test_every_row_is_dispatched(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=_off("light.kitchen", "light.hall")
        )

        assert result["total_operations"] == 2
        assert result["successful_commands"] == 2
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]
        kitchen = hass.states.get("light.kitchen")
        hall = hass.states.get("light.hall")
        assert kitchen is not None and hall is not None
        assert (kitchen.state, hall.state) == ("off", "off")

    async def test_rows_sent_as_a_json_string_are_parsed(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=json.dumps(_off("light.kitchen", "light.hall"))
        )

        assert result["successful_commands"] == 2
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]

    async def test_the_registered_tool_runs_a_batch(
        self,
        core_client: HomeAssistantClient,
        devices: Devices,
    ) -> None:
        mcp = FastMCP("test")
        register_service_tools(
            mcp, core_client, device_tools=DeviceControlTools(core_client)
        )
        tool = await mcp.get_tool("ha_call_service")

        result = await tool.run({"operations": _off("light.kitchen", "light.hall")})

        assert (result.structured_content or {})["successful_commands"] == 2
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]


# --- a bad row does not stop the good ones -----------------------------------


class TestOneBadRow:
    async def test_a_row_missing_an_action_is_reported_beside_the_one_that_ran(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {"entity_id": "light.kitchen", "action": "off"},
                {"entity_id": "light.hall"},
            ]
        )

        assert result["total_operations"] == 2
        assert result["successful_commands"] == 1
        assert result["failed_commands"] == 1
        assert result["skipped_operations"] == 1
        assert [detail["index"] for detail in result["skipped_details"]] == [1]
        assert "required fields" in result["skipped_details"][0]["error"]["message"]
        assert devices.targets() == ["light.kitchen"]
        hall = hass.states.get("light.hall")
        assert hall is not None and hall.state == "on"

    async def test_a_row_with_an_unknown_action_keeps_its_own_error(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {"entity_id": "light.kitchen", "action": "off"},
                {"entity_id": "light.hall", "action": "fly"},
            ]
        )

        assert result["successful_commands"] == 1
        assert result["results"][1]["error"]["code"] == ErrorCode.SERVICE_INVALID_ACTION
        assert devices.targets() == ["light.kitchen"]


# --- the component serves the batch ------------------------------------------


class TestTheComponentServesTheBatch:
    async def test_the_rows_go_through_the_component_bulk_frame(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        devices: Devices,
    ) -> None:
        """Every row is one server-resolved row of the component's batch frame:
        no per-row REST call, and each row comes back confirmed inline."""
        tools = ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        )

        with (
            received(hass, BULK) as seen,
            patch.object(
                component_core_client,
                "call_service",
                AsyncMock(wraps=component_core_client.call_service),
            ) as post,
        ):
            result = await tools.ha_call_service(
                operations=_off("light.kitchen", "light.hall")
            )

        assert result["successful_commands"] == 2
        assert [row["verification_method"] for row in result["results"]] == [
            "component_state_change",
            "component_state_change",
        ]
        assert result["operation_ids"] == []
        post.assert_not_awaited()
        (frame,) = seen[BULK]
        assert [
            (row["domain"], row["service"], row["entity_ids"])
            for row in frame["operations"]
        ] == [
            ("light", "turn_off", ["light.kitchen"]),
            ("light", "turn_off", ["light.hall"]),
        ]
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]
        hall = hass.states.get("light.hall")
        assert hall is not None and hall.state == "off"


# --- the batch rules that must not get lost in the fold ----------------------


class TestTheBatchGuards:
    async def test_a_batch_where_every_row_fails_dispatches_nothing(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        payload = await rejected_call_body(
            tools.ha_call_service(operations=[{"entity_id": "light.kitchen"}])
        )

        assert payload["error"]["code"] == ErrorCode.VALIDATION_INVALID_PARAMETER
        assert (
            "All 1 operation(s) failed validation; nothing was dispatched"
            in payload["error"]["message"]
        )
        assert devices.calls == []

    async def test_a_group_together_with_its_own_member_is_refused(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
    ) -> None:
        devices = await set_up_devices(
            hass,
            {"light.room": "on", "light.room_lamp": "on"},
            members={"light.room": ["light.room_lamp"]},
        )

        payload = await rejected_call_body(
            tools.ha_call_service(operations=_off("light.room", "light.room_lamp"))
        )

        assert "group/aggregate entity" in payload["error"]["message"]
        assert "light.room_lamp" in payload["error"]["message"]
        assert devices.calls == []

    async def test_an_empty_batch_is_refused(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        payload = await rejected_call_body(tools.ha_call_service(operations=[]))

        assert "No operations provided" in payload["error"]["message"]
        assert devices.calls == []

    @pytest.mark.parametrize(
        ("given", "named"),
        [
            pytest.param({"domain": "light"}, "domain", id="domain"),
            pytest.param({"service": "turn_off"}, "service", id="service"),
            pytest.param({"entity_id": "light.kitchen"}, "entity_id", id="entity-id"),
            pytest.param(
                {"target": {"entity_id": "light.kitchen"}}, "target", id="target"
            ),
            pytest.param({"data": {"brightness": 4}}, "data", id="data"),
            pytest.param({"ws_command": "get_states"}, "ws_command", id="ws-command"),
            pytest.param({"return_response": True}, "return_response", id="response"),
            pytest.param({"verbose": True}, "verbose", id="verbose"),
        ],
    )
    async def test_a_service_call_parameter_beside_operations_is_refused(
        self,
        tools: ServiceTools,
        devices: Devices,
        given: dict[str, Any],
        named: str,
    ) -> None:
        payload = await rejected_call_body(
            tools.ha_call_service(operations=_off("light.kitchen"), **given)
        )

        assert payload["parameter"] == named
        assert "cannot be used with 'operations'" in payload["error"]["message"]
        assert devices.calls == []
