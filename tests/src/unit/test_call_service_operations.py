"""``ha_call_service`` takes an ``operations`` batch (#2632).

Each row uses the single-call vocabulary: ``domain`` and ``service``, plus
optional ``entity_id``, ``target`` and ``data``. Each row validates and
resolves its own target with Core's extraction, then dispatches through the
component's ``ha_mcp_tools/call_action`` command. A row that fails validation
is reported in ``skipped_details`` beside the rows that ran, and a batch in
which every row fails stops before any dispatch. A batch that targets a group
together with one of its own members fails closed.

The lights below are devices under Core's own ``light`` integration, so every
call, expansion and state is Core's.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.helpers import area_registry as ar

from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools, register_service_tools

from ._command_faults import received
from ._llm_api_helpers import set_up_core_apis
from ._switched_states import Devices, recording_service, set_up_devices
from ._tool_errors import rejected_call_body

CALL_ACTION = "ha_mcp_tools/call_action"


@pytest.fixture(autouse=True)
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_devices(hass, {"light.kitchen": "on", "light.hall": "on"})


@pytest.fixture
def tools(component_core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(
        component_core_client, DeviceControlTools(component_core_client)
    )


def _off(*entity_ids: str) -> list[dict[str, Any]]:
    return [
        {"domain": "light", "service": "turn_off", "entity_id": entity_id}
        for entity_id in entity_ids
    ]


def _link_entity(hass: HomeAssistant, entity_id: str, area_id: str) -> None:
    from homeassistant.helpers import entity_registry as er

    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    assert entry is not None
    registry.async_update_entity(entity_id, area_id=area_id)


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

        assert result["success"] is True
        assert result["total_operations"] == 2
        assert result["successful_commands"] == 2
        assert result["failed_commands"] == 0
        assert result["skipped_operations"] == 0
        assert result["operation_ids"] == []
        assert [row["index"] for row in result["results"]] == [0, 1]
        assert [row["success"] for row in result["results"]] == [True, True]
        assert [row["core_answer"] for row in result["results"]] == [
            {"success": True},
            {"success": True},
        ]
        assert all(
            row["context_id"] and row["context"] == {"id": row["context_id"]}
            for row in result["results"]
        )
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
        component_core_client: HomeAssistantClient,
        devices: Devices,
    ) -> None:
        mcp = FastMCP("test")
        register_service_tools(
            mcp,
            component_core_client,
            device_tools=DeviceControlTools(component_core_client),
        )
        tool = await mcp.get_tool("ha_call_service")

        result = await tool.run({"operations": _off("light.kitchen", "light.hall")})

        assert (result.structured_content or {})["successful_commands"] == 2
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]

    async def test_a_row_target_is_expanded_by_core(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        area_registry: ar.AreaRegistry,
        devices: Devices,
    ) -> None:
        kitchen = area_registry.async_create("Kitchen")
        _link_entity(hass, "light.kitchen", kitchen.id)

        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_on",
                    "target": {"area_id": kitchen.id},
                    "data": {"brightness": 10},
                }
            ]
        )

        row = result["results"][0]
        assert row["success"] is True
        assert row["entity_id"] == "light.kitchen"
        assert row["target"] == {"area_id": kitchen.id}
        assert devices.targets() == ["light.kitchen"]
        assert devices.calls[0].data == {"brightness": 10}
        state = hass.states.get("light.kitchen")
        assert state is not None and state.attributes["brightness"] == 10

    async def test_a_row_service_response_is_returned_whole(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
    ) -> None:
        async def echo(call: ServiceCall) -> ServiceResponse:
            return {"echo": call.data}

        hass.services.async_register(
            "test", "echo", echo, supports_response=SupportsResponse.OPTIONAL
        )

        result = await tools.ha_call_service(
            operations=[{"domain": "test", "service": "echo", "data": {"value": "hi"}}]
        )

        row = result["results"][0]
        assert row["success"] is True
        assert row["service_response"] == {"echo": {"value": "hi"}}
        assert row["core_answer"] == {"response": {"echo": {"value": "hi"}}}


# --- a bad row does not stop the good ones -----------------------------------


class TestOneBadRow:
    async def test_a_row_missing_a_service_is_reported_beside_the_one_that_ran(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen",
                },
                {"domain": "light", "entity_id": "light.hall"},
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

    async def test_a_row_with_an_unknown_key_is_skipped(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen",
                },
                {"domain": "light", "service": "turn_off", "action": "off"},
            ]
        )

        assert result["successful_commands"] == 1
        detail = result["skipped_details"][0]
        assert detail["index"] == 1
        assert "unsupported key(s): action" in detail["error"]["message"]
        assert devices.targets() == ["light.kitchen"]

    async def test_a_row_whose_service_core_refuses_keeps_its_own_error(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen",
                },
                {"domain": "light", "service": "fly", "entity_id": "light.hall"},
            ]
        )

        assert result["successful_commands"] == 1
        assert result["failed_commands"] == 1
        row = result["results"][1]
        assert row["index"] == 1
        assert row["success"] is False
        assert row["command_sent"] is False
        assert row["error"]["code"] == ErrorCode.SERVICE_CALL_FAILED
        assert "does not exist" in row["error"]["message"]
        assert devices.targets() == ["light.kitchen"]


# --- the component serves each row over call_action --------------------------


class TestTheComponentServesTheBatch:
    async def test_each_row_goes_through_a_call_action_frame(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        devices: Devices,
    ) -> None:
        tools = ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        )

        with (
            received(hass, CALL_ACTION) as seen,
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
        post.assert_not_awaited()
        frames = seen[CALL_ACTION]
        assert [frame["action"] for frame in frames] == [
            "light.turn_off",
            "light.turn_off",
        ]
        assert [frame["target"] for frame in frames] == [
            {"entity_id": "light.kitchen"},
            {"entity_id": "light.hall"},
        ]
        context_ids = [row["context_id"] for row in result["results"]]
        assert all(context_ids)
        assert len(set(context_ids)) == 2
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
            tools.ha_call_service(operations=[{"domain": "light"}])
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
            pytest.param({"result_fields": ["state"]}, "result_fields", id="fields"),
            pytest.param(
                {"result_attribute_keys": ["brightness"]},
                "result_attribute_keys",
                id="attribute-keys",
            ),
            pytest.param({"wait": False}, "wait", id="wait"),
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

    async def test_parallel_false_is_refused_on_a_single_call(
        self,
        tools: ServiceTools,
        devices: Devices,
    ) -> None:
        payload = await rejected_call_body(
            tools.ha_call_service(
                domain="light",
                service="turn_off",
                entity_id="light.kitchen",
                parallel=False,
            )
        )

        assert payload["parameter"] == "parallel"
        assert "batch-mode parameter" in payload["error"]["message"]
        assert devices.calls == []

    async def test_operations_require_the_component(
        self,
        core_client: HomeAssistantClient,
        hass: HomeAssistant,
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})
        tools = ServiceTools(core_client, DeviceControlTools(core_client))

        payload = await rejected_call_body(
            tools.ha_call_service(operations=_off("light.kitchen"))
        )

        assert payload["error"]["code"] == ErrorCode.COMPONENT_NOT_INSTALLED
        assert devices.calls == []

    async def test_a_target_requires_the_component(
        self,
        core_client: HomeAssistantClient,
        hass: HomeAssistant,
    ) -> None:
        devices = await set_up_devices(hass, {"light.kitchen": "on"})
        tools = ServiceTools(core_client, DeviceControlTools(core_client))

        payload = await rejected_call_body(
            tools.ha_call_service(
                domain="light",
                service="turn_off",
                target={"entity_id": "light.kitchen"},
            )
        )

        assert payload["error"]["code"] == ErrorCode.COMPONENT_NOT_INSTALLED
        assert devices.calls == []

    async def test_a_missing_entity_is_skipped_beside_the_one_that_runs(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen",
                },
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.missing",
                },
            ]
        )

        assert result["total_operations"] == 2
        assert result["successful_commands"] == 1
        assert result["failed_commands"] == 1
        assert result["skipped_operations"] == 1
        detail = result["skipped_details"][0]
        assert detail["index"] == 1
        assert detail["error"]["code"] == ErrorCode.ENTITY_NOT_FOUND
        assert devices.targets() == ["light.kitchen"]
        kitchen = hass.states.get("light.kitchen")
        assert kitchen is not None and kitchen.state == "off"

    async def test_a_comma_separated_entity_id_reaches_every_entity(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen,light.hall",
                }
            ]
        )

        assert result["successful_commands"] == 1
        assert result["failed_commands"] == 0
        assert sorted(devices.targets()) == ["light.hall", "light.kitchen"]
        for entity_id in ("light.kitchen", "light.hall"):
            state = hass.states.get(entity_id)
            assert state is not None and state.state == "off"

    async def test_a_reserved_domain_row_is_skipped_and_the_valid_row_runs(
        self,
        tools: ServiceTools,
        hass: HomeAssistant,
        devices: Devices,
    ) -> None:
        token_calls = recording_service(hass, "ha_mcp_tools", "get_caller_token")

        result = await tools.ha_call_service(
            operations=[
                {
                    "domain": "light",
                    "service": "turn_off",
                    "entity_id": "light.kitchen",
                },
                {"domain": "ha_mcp_tools", "service": "get_caller_token"},
            ]
        )

        assert result["successful_commands"] == 1
        assert result["skipped_operations"] == 1
        detail = result["skipped_details"][0]
        assert detail["index"] == 1
        assert "'ha_mcp_tools' domain" in detail["error"]["message"]
        assert token_calls == []
        assert devices.targets() == ["light.kitchen"]

    async def test_hidden_rows_are_skipped_before_dispatch(
        self,
        tools: ServiceTools,
        devices: Devices,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        async def hidden(client: Any, *, legacy_no_component: bool = False) -> set[str]:
            return {"light.hall"}

        monkeypatch.setattr(
            "ha_mcp.tools.tools_service.load_service_target_hidden", hidden
        )

        result = await tools.ha_call_service(
            operations=_off("light.kitchen", "light.hall")
        )

        assert devices.targets() == ["light.kitchen"]
        assert result["successful_commands"] == 1
        assert result["skipped_operations"] == 1
        detail = result["skipped_details"][0]
        assert detail["index"] == 1
        assert "target matches no visible entities" in detail["error"]["message"]
        assert "light.hall" not in detail["error"]["message"]
        assert not any("light.hall" in item for item in result["warnings"])
        assert any("hid 1 target entity" in item for item in result["warnings"])
