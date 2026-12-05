"""E2E tests for ``ha_manage_radio`` and ``ha_get_device`` on a Matter network
with a real device.

Core's ``matter`` integration connects to a Matter Server
(``MATTER_SERVER_IMAGE``), which commissions the dev environment's matter.js
virtual light. How the containers reach each other is described in
``..utilities.matter_device``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client
from ha_mcp.client import HomeAssistantClient

from ..utilities.assertions import MCPAssertions
from ..utilities.cleanup import CleanupSteps
from ..utilities.matter_device import start_matter_rig
from ..utilities.wait_helpers import wait_for_condition

logger = logging.getLogger(__name__)

_COMMISSIONING_SECONDS = 300


@dataclass(frozen=True)
class MatterNetwork:
    """The ``matter`` config entry and the device of the virtual light."""

    entry_id: str
    device_id: str


async def _matter(mcp_client: Client, command: str, **arguments: Any) -> Any:
    """Send one Matter command that must succeed; return Core's answer."""
    async with MCPAssertions(mcp_client) as mcp:
        out: dict[str, Any] = await mcp.call_tool_success(
            "ha_manage_radio",
            {"radio": "matter", "command": f"matter/{command}", **arguments},
        )
    return out["result"]


async def _light_device_id(ha_client: HomeAssistantClient) -> str | None:
    """The device Home Assistant registered for the light, once it has one."""
    listed = await ha_client.send_websocket_message(
        {"type": "config/device_registry/list"}
    )
    found = [
        device["id"]
        for device in listed["result"]
        if any(domain == "matter" for domain, _ in device.get("identifiers", ()))
    ]
    return found[0] if found else None


@pytest.fixture(scope="class")
async def matter_network(
    mcp_client: Client, ha_client: HomeAssistantClient
) -> AsyncIterator[MatterNetwork]:
    """Core's ``matter`` integration with the virtual light commissioned.

    The entry is removed afterwards: the session's Home Assistant has no radio
    for every test outside the class.
    """
    rig = await asyncio.to_thread(start_matter_rig)
    entry_id: str | None = None
    try:
        async with MCPAssertions(mcp_client) as mcp:
            created = await mcp.call_tool_success(
                "ha_set_integration", {"domain": "matter", "config": {"url": rig.url}}
            )
        entry_id = created["entry_id"]
        await _matter(
            mcp_client,
            "commission",
            data={"code": rig.pairing_code},
            timeout=_COMMISSIONING_SECONDS,
        )
        device_id = None

        async def registered() -> bool:
            nonlocal device_id
            device_id = await _light_device_id(ha_client)
            return device_id is not None

        assert await wait_for_condition(
            registered,
            timeout=_COMMISSIONING_SECONDS,
            poll_interval=1,
            condition_name="the commissioned light has a device",
        )
        assert device_id is not None
        yield MatterNetwork(entry_id, device_id)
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
                await asyncio.to_thread(rig.stop)


@pytest.mark.container_only
class TestMatterNetwork:
    """``ha_manage_radio`` and ``ha_get_device`` on a Matter server with one
    commissioned light."""

    async def test_node_diagnostics_report_the_light(
        self, mcp_client: Client, matter_network: MatterNetwork
    ) -> None:
        diagnostics = await _matter(
            mcp_client,
            "node_diagnostics",
            data={"device_id": matter_network.device_id},
        )

        assert diagnostics["available"] is True
        assert diagnostics["ip_adresses"]

    async def test_the_device_carries_the_nodes_diagnostics(
        self, mcp_client: Client, matter_network: MatterNetwork
    ) -> None:
        """``ha_get_device`` adds the node's diagnostics as the server reports
        them, its IP addresses under their correct name although the server
        spells the field ``ip_adresses``."""
        async with MCPAssertions(mcp_client) as mcp:
            out = await mcp.call_tool_success(
                "ha_get_device", {"device_id": matter_network.device_id}
            )
        server = await _matter(
            mcp_client,
            "node_diagnostics",
            data={"device_id": matter_network.device_id},
        )

        device = out["device"]
        assert device["integration_type"] == "matter"
        diagnostics = device["node_diagnostics"]
        assert diagnostics["available"] is True
        assert diagnostics["ip_addresses"]
        server["ip_addresses"] = server.pop("ip_adresses")
        assert diagnostics == {key: server[key] for key in diagnostics}

    async def test_a_commissioned_node_answers_a_ping(
        self, mcp_client: Client, matter_network: MatterNetwork
    ) -> None:
        pinged = await _matter(
            mcp_client, "ping_node", data={"device_id": matter_network.device_id}
        )

        # Host networking: the node also lists other test containers' veth
        # addresses, and not every one of them answers.
        assert any(pinged.values())

    async def test_a_commissioning_window_opens_on_the_light(
        self, mcp_client: Client, matter_network: MatterNetwork
    ) -> None:
        window = await _matter(
            mcp_client,
            "open_commissioning_window",
            data={"device_id": matter_network.device_id},
        )

        assert window["setup_manual_code"]
        assert window["setup_qr_code"].startswith("MT:")

    async def test_removing_a_fabric_is_refused_without_confirm(
        self, mcp_client: Client, matter_network: MatterNetwork
    ) -> None:
        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_failure(
                "ha_manage_radio",
                {
                    "radio": "matter",
                    "command": "matter/remove_matter_fabric",
                    "data": {
                        "device_id": matter_network.device_id,
                        "fabric_index": 1,
                    },
                },
                expected_error="confirm=True",
            )
