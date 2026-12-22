"""``ha_call_service`` operations mode: which rows run, which are skipped,
and what each one reports.

The tool runs on the server's own client against a real ``hass``; the lights
are devices below Core's own ``light`` integration (``_switched_states``), so
every call and state is Core's.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools, register_service_tools

from ._llm_api_helpers import set_up_core_apis
from ._operations import operations_without_listener as operations_without_listener
from ._switched_states import Devices, Received, set_up_devices


@pytest.fixture(autouse=True)
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    lights = ("light.valid", "light.kitchen", "light.ok", "light.also_ok")
    return await set_up_devices(hass, dict.fromkeys(lights, "off"))


def _tools(client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(client, DeviceControlTools(client))


async def _rejected_batch(
    client: HomeAssistantClient, operations: list[Any]
) -> dict[str, Any]:
    """The structured payload of a batch the tool refused as a whole."""
    with pytest.raises(ToolError) as exc_info:
        await _tools(client).ha_call_service(operations=operations)
    payload: dict[str, Any] = json.loads(str(exc_info.value))
    assert payload["success"] is False
    return payload


async def _run_tool(
    client: HomeAssistantClient, operations: list[Any]
) -> dict[str, Any]:
    """Call the registered ``ha_call_service`` as an MCP client would."""
    mcp = FastMCP("test")
    register_service_tools(mcp, client, device_tools=DeviceControlTools(client))
    tool = await mcp.get_tool("ha_call_service")
    result = await tool.run({"operations": operations})
    data: dict[str, Any] = result.structured_content or {}
    return data


# --- a batch with nothing valid is refused ------------------------------------


async def test_an_empty_batch_is_refused(
    component_core_client: HomeAssistantClient,
) -> None:
    payload = await _rejected_batch(component_core_client, [])

    assert "No operations provided" in payload["error"]["message"]


@pytest.mark.parametrize(
    ("operation", "named"),
    [
        pytest.param({"domain": "light"}, ["service"], id="no-service"),
        pytest.param({"service": "turn_off"}, ["domain"], id="no-domain"),
        pytest.param({}, ["domain", "service"], id="neither"),
    ],
)
async def test_an_all_invalid_batch_dispatches_nothing_and_names_the_missing_fields(
    component_core_client: HomeAssistantClient,
    devices: Devices,
    operation: dict[str, Any],
    named: list[str],
) -> None:
    payload = await _rejected_batch(component_core_client, [operation])

    assert "All 1 operation(s) failed validation" in payload["error"]["message"]
    (detail,) = payload["skipped_details"]
    assert detail["index"] == 0
    assert all(field in detail["error"]["message"] for field in named)
    assert devices.calls == []


async def test_rows_that_are_not_objects_are_each_reported(
    component_core_client: HomeAssistantClient,
) -> None:
    payload = await _rejected_batch(component_core_client, ["not a dict", 123, None])

    assert "All 3 operation(s) failed validation" in payload["error"]["message"]
    assert [d["index"] for d in payload["skipped_details"]] == [0, 1, 2]
    assert all(
        "not a dict" in d["error"]["message"] for d in payload["skipped_details"]
    )


async def test_a_refused_batch_tells_the_caller_the_row_shape(
    component_core_client: HomeAssistantClient,
) -> None:
    payload = await _rejected_batch(component_core_client, [{"domain": "light"}])

    suggestions = payload["error"]["suggestions"]
    assert any("domain" in s and "service" in s for s in suggestions)
    assert any("turn_on" in s for s in suggestions)


async def test_a_skipped_row_is_echoed_back_as_sent(
    component_core_client: HomeAssistantClient,
) -> None:
    original_op = {
        "domain": "light",
        "service": "turn_on",
        "entity_id": "light.valid",
        "parameters": {"brightness": 100},
    }

    payload = await _rejected_batch(component_core_client, [original_op])

    assert payload["skipped_details"][0]["operation"] == original_op


# --- invalid rows are skipped, valid ones still run ---------------------------


async def test_invalid_rows_are_skipped_while_the_valid_row_runs(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    result = await _tools(component_core_client).ha_call_service(
        operations=[
            {"domain": "light", "service": "turn_on", "entity_id": "light.valid"},
            {"domain": "light"},
            {"service": "turn_on"},
        ]
    )

    assert (result["total_operations"], result["successful_commands"]) == (3, 1)
    assert result["skipped_operations"] == 2
    assert [d["index"] for d in result["skipped_details"]] == [1, 2]
    assert devices.targets() == ["light.valid"]


async def test_a_row_with_obsolete_action_key_is_skipped_without_rejecting_the_batch(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    result = await _tools(component_core_client).ha_call_service(
        operations=[
            {
                "entity_id": "light.invalid",
                "action": "off",
                "domain": "light",
                "service": "turn_off",
            },
            {"domain": "light", "service": "turn_off", "entity_id": "light.valid"},
        ]
    )

    assert (result["skipped_operations"], result["successful_commands"]) == (1, 1)
    (detail,) = result["skipped_details"]
    assert detail["index"] == 0
    assert "unsupported key(s): action" in detail["error"]["message"]
    assert devices.targets() == ["light.valid"]


# --- the registered tool: schema failures stay per row ------------------------


async def test_a_row_with_obsolete_action_key_sent_to_the_tool_is_skipped(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    data = await _run_tool(
        component_core_client,
        [
            {
                "entity_id": "light.invalid",
                "action": "off",
                "domain": "light",
                "service": "turn_off",
            },
            {"domain": "light", "service": "turn_off", "entity_id": "light.valid"},
        ],
    )

    assert (data["successful_commands"], data["skipped_operations"]) == (1, 1)
    assert "action" in data["skipped_details"][0]["error"]["message"]
    assert devices.targets() == ["light.valid"]


async def test_a_malformed_row_never_writes_its_values_to_the_log(
    component_core_client: HomeAssistantClient,
    devices: Devices,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        data = await _run_tool(
            component_core_client,
            [
                {"domain": "light", "service": "turn_off", "entity_id": "light.valid"},
                {
                    "entity_id": "light.alarm",
                    "action": "off",
                    "service_data": {"code": "SENTINEL-SECRET-1234"},
                },
            ],
        )

    assert "SENTINEL-SECRET-1234" not in caplog.text
    assert data["successful_commands"] == 1
    assert devices.targets() == ["light.valid"]


async def test_every_malformed_row_is_reported_without_aborting_the_batch(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    valid = {
        "domain": "light",
        "service": "turn_off",
        "entity_id": "light.valid",
    }
    data = await _run_tool(
        component_core_client,
        [
            {"service": "turn_off", "entity_id": "light.valid"},
            {"domain": "light", "entity_id": "light.valid"},
            {**valid, "action": "off"},
            {**valid, "parameters": {"brightness": 1}},
            {**valid, "data": "{not-json"},
            {**valid, "data": "null"},
            {**valid, "data": "[1, 2]"},
            {**valid, "target": "[1]"},
            {**valid, 1: "x"},
            valid,
        ],
    )

    assert (data["successful_commands"], data["skipped_operations"]) == (1, 9)
    assert [d["index"] for d in data["skipped_details"]] == list(range(9))
    messages = [d["error"]["message"] for d in data["skipped_details"]]
    assert any("required fields" in m for m in messages)
    assert any("unsupported key(s): action" in m for m in messages)
    assert any("unsupported key(s): parameters" in m for m in messages)
    assert any("data" in m for m in messages)
    assert any("target" in m for m in messages)
    assert any("unsupported key(s): 1" in m for m in messages)
    assert devices.targets() == ["light.valid"]


async def test_a_numeric_entity_id_and_list_data_are_skipped(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    """A numeric entity_id and a JSON list data each need their own skip."""
    data = await _run_tool(
        component_core_client,
        [
            {"domain": "light", "service": "turn_off", "entity_id": 123},
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.list_parameters",
                "data": "[1, 2]",
            },
            {"domain": "light", "service": "turn_off", "entity_id": "light.valid"},
        ],
    )

    assert data["successful_commands"] == 1
    assert [d["index"] for d in data["skipped_details"]] == [0, 1]
    messages = [d["error"]["message"] for d in data["skipped_details"]]
    assert "entity_id" in messages[0]
    assert "data" in messages[1]
    assert devices.targets() == ["light.valid"]


async def test_light_data_sent_as_json_reaches_the_light_service(
    component_core_client: HomeAssistantClient,
    hass: HomeAssistant,
    devices: Devices,
) -> None:
    await _run_tool(
        component_core_client,
        [
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.kitchen",
                "data": '{"brightness_pct": 42}',
            }
        ],
    )

    # Core's light service turns the percentage into its 0-255 brightness.
    assert devices.calls == [
        Received("light.kitchen", "turn_on", {"brightness": round(42 * 255 / 100)})
    ]
    state = hass.states.get("light.kitchen")
    assert state is not None


# --- a failing row keeps its own error, the others still run ------------------


async def test_a_missing_entity_does_not_stop_the_sequential_batch(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    result = await _tools(component_core_client).ha_call_service(
        operations=[
            {"domain": "light", "service": "turn_on", "entity_id": "light.ok"},
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.missing",
            },
            {
                "domain": "light",
                "service": "turn_on",
                "entity_id": "light.also_ok",
            },
        ],
        parallel=False,
    )

    assert (result["total_operations"], result["successful_commands"]) == (3, 2)
    assert result["skipped_operations"] == 1
    (detail,) = result["skipped_details"]
    assert detail["index"] == 1
    assert detail["error"]["code"] == ErrorCode.ENTITY_NOT_FOUND
    assert devices.targets() == ["light.ok", "light.also_ok"]


async def test_an_entity_id_without_a_domain_is_refused_before_dispatch(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    payload = await _rejected_batch(
        component_core_client,
        [{"domain": "light", "service": "turn_on", "entity_id": "kitchen"}],
    )

    assert payload["error"]["code"] == ErrorCode.VALIDATION_INVALID_PARAMETER.value
    assert devices.targets() == []


async def test_a_parallel_row_keeps_its_own_error_code(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    """A refused service is reported separately from the row that ran."""
    result = await _tools(component_core_client).ha_call_service(
        operations=[
            {"domain": "light", "service": "turn_on", "entity_id": "light.ok"},
            {"domain": "light", "service": "fly", "entity_id": "light.kitchen"},
        ],
        parallel=True,
    )

    assert (result["total_operations"], result["successful_commands"]) == (2, 1)
    assert result["results"][1]["error"]["code"] == ErrorCode.SERVICE_CALL_FAILED
    assert devices.targets() == ["light.ok"]
