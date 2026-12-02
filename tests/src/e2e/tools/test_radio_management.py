"""E2E tests for the ``ha_manage_radio`` tool and the system-health radio includes.

The E2E testcontainer is a bare Home Assistant Core image with NO radio
integrations configured (no ``zwave_js`` / ``zha`` / ``matter`` / ``otbr``).
Without one, this suite verifies over the real MCP/WebSocket/REST plumbing:

1. Tool registration: ``ha_manage_radio`` is discoverable and callable.
2. The listing names each of the radio's integrations with its config entry.
3. The ``thread_network`` / ``matter_network`` includes on
   ``ha_get_system_health`` return their sections without crashing (each may
   carry an ``error`` marker on a radio-less container).

Stored Thread datasets are also tested without radio hardware.

``TestZwaveNetwork`` sends Z-Wave commands to Core's ``zwave_js`` integration,
connected to a Z-Wave JS server on zwave-js's mock controller
(``tests/zwave_mock``). Zigbee, Matter and the Thread border router commands
are exercised by the unit tests only.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client import HomeAssistantClient

from ..utilities.assertions import MCPAssertions, parse_mcp_result
from ..utilities.cleanup import CleanupSteps
from ..utilities.wait_helpers import wait_for_tool_result
from ..utilities.zwave_mock import NODE_ID, start_zwave_mock

logger = logging.getLogger(__name__)


@pytest.mark.asyncio
async def test_ha_manage_radio_is_registered(mcp_client):
    """ha_manage_radio is auto-discovered and exposed by the MCP server."""
    tools = await mcp_client.list_tools()
    tool_names = [tool.name for tool in tools]
    assert "ha_manage_radio" in tool_names, (
        f"ha_manage_radio not registered; available tools: {sorted(tool_names)}"
    )


@pytest.mark.asyncio
async def test_the_listing_names_each_integration_of_the_radio(mcp_client):
    """Thread's commands come from two integrations, each with its entry."""
    async with MCPAssertions(mcp_client) as mcp:
        data = await mcp.call_tool_success("ha_manage_radio", {"radio": "thread"})

    assert set(data["entries"]) == {"thread", "otbr"}
    assert data["entries"]["otbr"] == []


@pytest.mark.asyncio
async def test_system_health_thread_and_matter_includes(mcp_client):
    """ha_get_system_health surfaces the thread_network/matter_network sections.

    Both are WebSocket-backed sections. On a container whose system_health
    baseline is unavailable the whole call surfaces a "not available" error
    (skip, mirroring the sibling zwave_network/zha_network tests). When the
    baseline is up, both sections are present; on a radio-less container each may
    carry an ``error`` marker, which is acceptable.
    """
    result = await mcp_client.call_tool(
        "ha_get_system_health", {"include": "thread_network,matter_network"}
    )
    data = parse_mcp_result(result)
    logger.info(f"system_health thread+matter result: {data}")

    if not data.get("success"):
        error_msg = str(data.get("error", ""))
        if "not available" in error_msg.lower():
            pytest.skip("system_health not available in test environment")
        pytest.fail(f"system_health thread+matter include failed: {error_msg}")

    assert "thread_network" in data, (
        "Missing 'thread_network' when include='thread_network'"
    )
    assert "matter_network" in data, (
        "Missing 'matter_network' when include='matter_network'"
    )
    # Both sections are dicts; on a radio-less container they legitimately carry
    # an absent-integration ``error`` marker, so assert shape, not content.
    assert isinstance(data["thread_network"], dict)
    assert isinstance(data["matter_network"], dict)


@pytest.mark.asyncio
async def test_thread_dataset_lifecycle_without_border_router(
    mcp_client: Client, ha_client: HomeAssistantClient
) -> None:
    """Switch preferences and remove stale datasets through real HA commands.

    HA cannot clear the preferred dataset through its API. The final dataset
    remains in the disposable HA fixture and is removed with fixture teardown,
    so ``ha_get_system_health`` must read it back as Core lists it.
    """
    # Valid synthetic dataset: channel 15, PAN 0x1234, no border router.
    dataset_tlv = (
        "0E080000000000010000000300000F35060004001FFFE0020811111111222222220708FDAD70BF"
        "E5AA15DD051000112233445566778899AABBCCDDEEFF030E4F70656E54687265616444656D6F01"
        "0212340410445F2B5CA6F2A93A55CE570A70EFEECB0C0402A0F7F8"
    )

    async def thread(command: str, **data: Any) -> dict[str, Any]:
        return await mcp.call_tool_success(
            "ha_manage_radio",
            {
                "radio": "thread",
                "command": f"thread/{command}",
                "data": data,
                "confirm": command == "delete_dataset",
            },
        )

    async with MCPAssertions(mcp_client) as mcp:
        entries = await ha_client.list_config_entries()
        if not any(entry["domain"] == "thread" for entry in entries):
            await mcp.call_tool_success("ha_set_integration", {"domain": "thread"})
        initial = await wait_for_tool_result(
            mcp_client,
            tool_name="ha_manage_radio",
            arguments={"radio": "thread", "command": "thread/list_datasets"},
            predicate=lambda data: data.get("success") is True,
            description="Thread dataset API is ready",
        )
        assert initial["result"]["datasets"] == []

        for source, pan_id in (
            ("e2e-old", "1111111122222222"),
            ("e2e-new", "1111111122222233"),
        ):
            await thread(
                "add_dataset_tlv",
                source=source,
                tlv=dataset_tlv.replace("1111111122222222", pan_id),
            )
        listed = await thread("list_datasets")
        datasets = {d["source"]: d["dataset_id"] for d in listed["result"]["datasets"]}
        old_id, new_id = datasets["e2e-old"], datasets["e2e-new"]
        await thread("set_preferred_dataset", dataset_id=old_id)
        await mcp.call_tool_failure(
            "ha_manage_radio",
            {
                "radio": "thread",
                "command": "thread/delete_dataset",
                "data": {"dataset_id": old_id},
                "confirm": True,
            },
            expected_error="attempt to remove preferred dataset",
        )
        await thread("set_preferred_dataset", dataset_id=new_id)
        await thread("delete_dataset", dataset_id=old_id)
        final = await thread("list_datasets")
        assert [
            (d["dataset_id"], d["preferred"]) for d in final["result"]["datasets"]
        ] == [(new_id, True)]
        health = await mcp.call_tool_success(
            "ha_get_system_health", {"include": "thread_network"}
        )
        core = await ha_client.send_websocket_message({"type": "thread/list_datasets"})
        assert health["thread_network"]["datasets"] == core["result"]["datasets"]


# zwave-js's InclusionState, as ``zwave_js/network_status`` reports it.
_INCLUDING = 1
_EXCLUDING = 2
# zwave-js's InclusionStrategy that a DSK needs.
_SECURITY_S2 = 4
# The parameters ``tests/zwave_mock/server.mjs`` gives its switch.
_LED_BRIGHTNESS = 1
_REPORT_INTERVAL = 2


@dataclass(frozen=True)
class ZwaveNetwork:
    """The ``zwave_js`` config entry and the device of the mock switch."""

    entry_id: str
    device_id: str


async def _zwave(mcp_client: Client, command: str, **arguments: Any) -> dict[str, Any]:
    """Send one Z-Wave command that must succeed; return Core's answer."""
    async with MCPAssertions(mcp_client) as mcp:
        out = await mcp.call_tool_success(
            "ha_manage_radio",
            {"radio": "zwave", "command": f"zwave_js/{command}", **arguments},
        )
    return out["result"]


async def _switch_device_id(ha_client: HomeAssistantClient) -> str:
    """The device Home Assistant registered for the mock switch."""
    listed = await ha_client.send_websocket_message(
        {"type": "config/device_registry/list"}
    )
    (device_id,) = [
        device["id"]
        for device in listed["result"]
        if any(
            domain == "zwave_js" and node.endswith(f"-{NODE_ID}")
            for domain, node in device.get("identifiers", ())
        )
    ]
    return device_id


async def _parameters_listed(mcp_client: Client, device_id: str) -> dict[str, Any]:
    """Wait until the switch's interview has found both parameters."""
    listed = await wait_for_tool_result(
        mcp_client,
        tool_name="ha_manage_radio",
        arguments={
            "radio": "zwave",
            "command": "zwave_js/get_config_parameters",
            "device_id": device_id,
        },
        predicate=lambda data: len(data["result"]) == 2,
        timeout=60,
        description="the mock switch's parameters are known",
    )
    return listed["result"]


@pytest.fixture(scope="class")
async def zwave_network(
    mcp_client: Client, ha_client: HomeAssistantClient
) -> AsyncIterator[ZwaveNetwork]:
    """Core's ``zwave_js`` integration on a mock controller with one switch.

    The entry is removed afterwards: the session's Home Assistant has no radio
    for every test outside the class.
    """
    container, url = await asyncio.to_thread(start_zwave_mock)
    entry_id: str | None = None
    try:
        async with MCPAssertions(mcp_client) as mcp:
            created = await mcp.call_tool_success(
                "ha_set_integration", {"domain": "zwave_js", "config": {"url": url}}
            )
        entry_id = created["entry_id"]
        await wait_for_tool_result(
            mcp_client,
            tool_name="ha_manage_radio",
            arguments={
                "radio": "zwave",
                "command": "zwave_js/network_status",
                "data": {"entry_id": entry_id},
            },
            predicate=lambda data: len(data["result"]["controller"]["nodes"]) == 2,
            timeout=60,
            description="the mock Z-Wave network is loaded",
        )
        device_id = await _switch_device_id(ha_client)
        await _parameters_listed(mcp_client, device_id)
        yield ZwaveNetwork(entry_id, device_id)
    finally:
        with CleanupSteps() as cleanup:
            if entry_id is not None:
                with cleanup.step():
                    async with MCPAssertions(mcp_client) as mcp:
                        await mcp.call_tool_success(
                            "ha_remove_helpers_integrations",
                            {"target": entry_id, "confirm": True},
                        )
            with cleanup.step():
                await asyncio.to_thread(container.stop)


async def _inclusion_state(mcp_client: Client, network: ZwaveNetwork) -> int:
    status = await _zwave(
        mcp_client, "network_status", data={"entry_id": network.entry_id}
    )
    state: int = status["controller"]["inclusion_state"]
    return state


async def _stop(
    ha_client: HomeAssistantClient, network: ZwaveNetwork, command: str
) -> None:
    """Put the controller back to idle for the next test."""
    reply = await ha_client.send_websocket_message(
        {"type": f"zwave_js/{command}", "entry_id": network.entry_id}
    )
    assert reply.get("success"), reply


@pytest.mark.container_only
class TestZwaveNetwork:
    """``ha_manage_radio`` on a loaded Z-Wave network."""

    async def test_network_status_reports_the_controller_and_its_nodes(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        status = await _zwave(
            mcp_client, "network_status", data={"entry_id": zwave_network.entry_id}
        )

        assert status["controller"]["own_node_id"] == 1
        assert [n["node_id"] for n in status["controller"]["nodes"]] == [1, NODE_ID]

    async def test_a_reachable_node_answers_a_ping_service_call(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        """zwave_js.ping is a service, so ha_call_service sends it."""
        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_success(
                "ha_call_service",
                {
                    "domain": "zwave_js",
                    "service": "ping",
                    "data": {"device_id": zwave_network.device_id},
                },
            )

    async def test_parameters_are_listed_with_their_metadata(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        listed = await _parameters_listed(mcp_client, zwave_network.device_id)

        by_number = {p["property"]: p for p in listed.values()}
        assert set(by_number) == {_LED_BRIGHTNESS, _REPORT_INTERVAL}
        brightness = by_number[_LED_BRIGHTNESS]["metadata"]
        assert (brightness["label"], brightness["min"], brightness["max"]) == (
            "LED brightness",
            0,
            10,
        )

    async def test_a_raw_parameter_read_is_answered_by_the_device(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        read = await _zwave(
            mcp_client,
            "get_raw_config_parameter",
            device_id=zwave_network.device_id,
            data={"property": _LED_BRIGHTNESS},
        )

        assert "value" in read

    async def test_a_written_parameter_reads_back(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        written = await _zwave(
            mcp_client,
            "set_config_parameter",
            device_id=zwave_network.device_id,
            data={"property": _REPORT_INTERVAL, "value": 900},
        )
        assert written["status"] == "accepted"

        await wait_for_tool_result(
            mcp_client,
            tool_name="ha_manage_radio",
            arguments={
                "radio": "zwave",
                "command": "zwave_js/get_config_parameters",
                "device_id": zwave_network.device_id,
            },
            predicate=lambda data: any(
                (p["property"], p["value"]) == (_REPORT_INTERVAL, 900)
                for p in data["result"].values()
            ),
            description="the written parameter is read back",
        )

    async def test_a_reinterview_starts_for_the_node_behind_a_device(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        await _zwave(mcp_client, "refresh_node_info", device_id=zwave_network.device_id)

        # The interview runs on; wait for it so later tests find the node idle.
        await _parameters_listed(mcp_client, zwave_network.device_id)

    async def test_a_network_route_rebuild_starts(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        started = await _zwave(
            mcp_client,
            "begin_rebuilding_routes",
            data={"entry_id": zwave_network.entry_id},
        )

        assert started is True

    async def test_inclusion_keeps_running_once_its_answer_came_back(
        self,
        mcp_client: Client,
        ha_client: HomeAssistantClient,
        zwave_network: ZwaveNetwork,
    ) -> None:
        """add_node streams events after its answer; the tool unsubscribes,
        and the controller stays in inclusion."""
        try:
            started = await _zwave(
                mcp_client,
                "add_node",
                data={
                    "entry_id": zwave_network.entry_id,
                    "inclusion_strategy": _SECURITY_S2,
                    "dsk": "11111-22222-33333-44444-55555-11111-22222-33333",
                },
            )

            assert started is True
            assert await _inclusion_state(mcp_client, zwave_network) == _INCLUDING
        finally:
            with CleanupSteps() as cleanup, cleanup.step():
                await _stop(ha_client, zwave_network, "stop_inclusion")

    async def test_exclusion_keeps_running_once_its_answer_came_back(
        self,
        mcp_client: Client,
        ha_client: HomeAssistantClient,
        zwave_network: ZwaveNetwork,
    ) -> None:
        try:
            started = await _zwave(
                mcp_client,
                "remove_node",
                data={"entry_id": zwave_network.entry_id},
                confirm=True,
            )

            assert started is True
            assert await _inclusion_state(mcp_client, zwave_network) == _EXCLUDING
        finally:
            with CleanupSteps() as cleanup, cleanup.step():
                await _stop(ha_client, zwave_network, "stop_exclusion")
