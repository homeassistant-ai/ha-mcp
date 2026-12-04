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
connected to the dev environment's Z-Wave emulator on zwave-js's mock
controller (``..utilities.zwave_mock``), where a device joins and leaves by
itself. Matter is in
``test_radio_matter.py``. Zigbee and the Thread border router commands are
exercised by the unit tests only.
"""

import asyncio
import logging
import re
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
# zwave_js_server.const.InclusionStrategy: DEFAULT (S2 when the device asks) and
# SECURITY_S2, the strategy a pre-shared DSK needs.
_DEFAULT_STRATEGY = 0
_SECURITY_S2 = 4
# zwave_js_server.const.SecurityClass.S2_AUTHENTICATED
_S2_AUTHENTICATED = 1
# The joining device appears 2 s after an inclusion starts (JOIN_DELAY_MS in
# the emulator's server.mjs); these windows leave room for a slow runner.
_JOIN_WINDOW = 15
_PROMPT_WINDOW = 20
# The line the emulator logs once for the joining device's fixed DSK and PIN.
_S2_LOG_LINE = re.compile(r"S2 DSK ([\d-]+), PIN (\d+)")
# The parameters the emulator gives its switch.
_LED_BRIGHTNESS = 1
_REPORT_INTERVAL = 2


@dataclass(frozen=True)
class ZwaveNetwork:
    """The ``zwave_js`` config entry, the device of the mock switch, and the
    DSK and PIN of the S2 device that joins during an inclusion."""

    entry_id: str
    device_id: str
    dsk: str
    pin: str


async def _zwave_reply(
    mcp_client: Client, command: str, **arguments: Any
) -> dict[str, Any]:
    """Send one Z-Wave command that must succeed; return the tool's reply."""
    async with MCPAssertions(mcp_client) as mcp:
        out: dict[str, Any] = await mcp.call_tool_success(
            "ha_manage_radio",
            {"radio": "zwave", "command": f"zwave_js/{command}", **arguments},
        )
    return out


async def _zwave(mcp_client: Client, command: str, **arguments: Any) -> Any:
    """Send one Z-Wave command that must succeed; return Core's answer."""
    return (await _zwave_reply(mcp_client, command, **arguments))["result"]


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
            "data": {"device_id": device_id},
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

    A second, S2 device joins when a test starts an inclusion and is removed by
    an exclusion.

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
        stdout, _ = await asyncio.to_thread(container.get_logs)
        match = _S2_LOG_LINE.search(stdout.decode())
        assert match, "server.mjs did not log the joining device's DSK and PIN"
        yield ZwaveNetwork(entry_id, device_id, dsk=match[1], pin=match[2])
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
        """zwave_js.ping exists only as a service; the tool calls it."""
        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_success(
                "ha_manage_radio",
                {
                    "radio": "zwave",
                    "command": "zwave_js.ping",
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
            data={"device_id": zwave_network.device_id, "property": _LED_BRIGHTNESS},
        )

        assert "value" in read

    async def test_a_written_parameter_reads_back(
        self, mcp_client: Client, zwave_network: ZwaveNetwork
    ) -> None:
        written = await _zwave(
            mcp_client,
            "set_config_parameter",
            data={
                "device_id": zwave_network.device_id,
                "property": _REPORT_INTERVAL,
                "value": 900,
            },
        )
        assert written["status"] == "accepted"

        await wait_for_tool_result(
            mcp_client,
            tool_name="ha_manage_radio",
            arguments={
                "radio": "zwave",
                "command": "zwave_js/get_config_parameters",
                "data": {"device_id": zwave_network.device_id},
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
        await _zwave(
            mcp_client, "refresh_node_info", data={"device_id": zwave_network.device_id}
        )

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
        """add_node sends events after its answer; without listen the tool
        says it collected none of those, releases the subscription, and the
        controller stays in inclusion. The checks run well inside the 2 s
        before the mock's device joins, and the inclusion stops right after."""
        try:
            reply = await _zwave_reply(
                mcp_client,
                "add_node",
                data={
                    "entry_id": zwave_network.entry_id,
                    "inclusion_strategy": _SECURITY_S2,
                    "dsk": "11111-22222-33333-44444-55555-11111-22222-33333",
                },
            )

            assert reply["result"] is True
            assert "pass listen=<seconds>" in reply["warnings"][0]
            assert any("planned_provisioning_entry" in w for w in reply["warnings"])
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

    async def test_an_s2_device_is_included_through_the_prompts_it_raises(
        self,
        mcp_client: Client,
        ha_client: HomeAssistantClient,
        zwave_network: ZwaveNetwork,
    ) -> None:
        """The prompts arrive as events of add_node, and each answer is a call
        of its own after that call has returned."""
        entry = {"entry_id": zwave_network.entry_id}
        before = await _zwave(mcp_client, "network_status", data=entry)
        known = {n["node_id"] for n in before["controller"]["nodes"]}
        expected = len(known) + 1
        try:
            started = await _zwave_reply(
                mcp_client,
                "add_node",
                data={**entry, "inclusion_strategy": _DEFAULT_STRATEGY},
                listen=_JOIN_WINDOW,
            )
            assert started["result"] is True
            (grant,) = [
                e for e in started["events"] if e["event"] == "grant security classes"
            ]
            requested = grant["requested_grant"]
            assert _S2_AUTHENTICATED in requested["securityClasses"]

            # The DSK prompt follows the grant; add_node, called again while the
            # inclusion runs, listens to it again.
            listener = asyncio.create_task(
                _zwave_reply(mcp_client, "add_node", data=entry, listen=_PROMPT_WINDOW)
            )
            await asyncio.sleep(3)
            await _zwave(
                mcp_client,
                "grant_security_classes",
                data={
                    **entry,
                    "securityClasses": requested["securityClasses"],
                    "clientSideAuth": requested["clientSideAuth"],
                },
            )
            (prompt,) = [
                e
                for e in (await listener)["events"]
                if e["event"] == "validate dsk and enter pin"
            ]
            # The prompt shows the DSK without the digits that are the PIN.
            assert zwave_network.dsk.endswith(prompt["dsk"])
            assert zwave_network.dsk.startswith(zwave_network.pin)

            await _zwave(
                mcp_client,
                "validate_dsk_and_enter_pin",
                data={**entry, "pin": zwave_network.pin},
            )
            await wait_for_tool_result(
                mcp_client,
                tool_name="ha_manage_radio",
                arguments={
                    "radio": "zwave",
                    "command": "zwave_js/network_status",
                    "data": entry,
                },
                # A failed S2 bootstrap still adds the device, without security.
                predicate=lambda data: (
                    len(data["result"]["controller"]["nodes"]) == expected
                    and all(
                        n["is_secure"] is True
                        for n in data["result"]["controller"]["nodes"]
                        if n["node_id"] not in known
                    )
                ),
                timeout=60,
                description="the S2 device joins the network securely",
            )
        finally:
            with CleanupSteps() as cleanup, cleanup.step():
                await _stop(ha_client, zwave_network, "stop_inclusion")

    async def test_exclusion_removes_the_device_that_joined(
        self,
        mcp_client: Client,
        ha_client: HomeAssistantClient,
        zwave_network: ZwaveNetwork,
    ) -> None:
        """The mock removes the device that joined last, here the one of the
        S2 inclusion test above; run alone, no device has joined."""
        entry = {"entry_id": zwave_network.entry_id}
        before = await _zwave(mcp_client, "network_status", data=entry)
        nodes = [n["node_id"] for n in before["controller"]["nodes"]]
        joined = max(set(nodes) - {1, NODE_ID})
        try:
            reply = await _zwave_reply(
                mcp_client, "remove_node", data=entry, confirm=True, listen=_JOIN_WINDOW
            )

            assert any(
                e["event"] == "node removed" and e["node"]["node_id"] == joined
                for e in reply["events"]
            )
            after = await _zwave(mcp_client, "network_status", data=entry)
            assert [n["node_id"] for n in after["controller"]["nodes"]] == [
                n for n in nodes if n != joined
            ]
        finally:
            with CleanupSteps() as cleanup, cleanup.step():
                await _stop(ha_client, zwave_network, "stop_exclusion")
