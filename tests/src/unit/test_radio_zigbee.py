"""``ha_manage_radio`` sending Zigbee (ZHA) commands to real Home Assistant Core.

Core's own ``zha`` integration answers every ``zha/*`` command, on a zigpy
radio that keeps the packets it sends and a light that answers them
(``_zha_radio_core.py``). A test asserts on what reached Core and on what went
out on the air.
"""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import zigpy.types as t
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from zigpy.topology import Topology
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import OnOff

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_radio import RadioTools

from ._command_faults import received
from ._tool_errors import error_of
from ._zha_core import COORDINATOR_IEEE, IEEE, set_up_zha
from ._zha_radio_core import ENDPOINT, LightNetworkRadio, light_network


@pytest.fixture
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


@pytest.fixture
def network() -> LightNetworkRadio:
    return light_network()


@pytest.fixture
async def zha_entry(hass: HomeAssistant, network: LightNetworkRadio) -> MockConfigEntry:
    """Core's ``zha`` integration running ``network``, with Core's ``config``."""
    assert await async_setup_component(hass, "config", {})
    entry = await set_up_zha(hass, network)
    network.sent.clear()
    return entry


def _device_id(hass: HomeAssistant, entry: MockConfigEntry, ieee: str) -> str:
    device = dr.async_get(hass).async_get_device_by_identifier(
        ("zha", ieee), entry.entry_id
    )
    assert device is not None
    return device.id


@pytest.fixture
def light_id(hass: HomeAssistant, zha_entry: MockConfigEntry) -> str:
    return _device_id(hass, zha_entry, IEEE)


def _general(
    network: LightNetworkRadio, cluster_id: int, command: foundation.GeneralCommand
) -> list[Any]:
    return [
        request
        for header, request in network.requests_to(cluster_id)
        if header.frame_control.is_general and header.command_id == command
    ]


async def test_a_device_target_is_sent_as_its_ieee_address(
    radio: RadioTools, network: LightNetworkRadio, light_id: str
) -> None:
    """The light's On/Off attribute is read over the air and comes back."""
    out = await radio.ha_manage_radio(
        radio="zigbee",
        command="zha/devices/clusters/attributes/value",
        device_id=light_id,
        data={
            "endpoint_id": ENDPOINT,
            "cluster_id": OnOff.cluster_id,
            "cluster_type": "in",
            "attribute": OnOff.AttributeDefs.on_off.id,
        },
    )

    assert out["result"] == str(t.Bool.true)
    # The first read is the tool's; ZHA reads more once the light answers.
    reads = _general(
        network, OnOff.cluster_id, foundation.GeneralCommand.Read_Attributes
    )
    assert reads[0].attribute_ids == [OnOff.AttributeDefs.on_off.id]


async def test_permit_through_a_device_names_its_address(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """Joining opens through the coordinator, which Core gets by IEEE address."""
    coordinator_id = _device_id(hass, zha_entry, COORDINATOR_IEEE)

    with received(hass, "zha/devices/permit") as core:
        out = await radio.ha_manage_radio(
            radio="zigbee",
            command="zha/devices/permit",
            device_id=coordinator_id,
            data={"duration": 30},
        )

    assert out["success"] is True
    assert [
        (msg["duration"], str(msg["ieee"])) for msg in core["zha/devices/permit"]
    ] == [(30, COORDINATOR_IEEE)]


async def test_a_network_backup_restores_as_core_returned_it(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """The backup comes back whole, network key included, so it restores."""
    created = await radio.ha_manage_radio(
        radio="zigbee", command="zha/network/backups/create"
    )
    backup = created["result"]["backup"]
    assert backup["network_info"]["network_key"]["key"]

    with received(hass, "zha/network/backups/restore") as core:
        out = await radio.ha_manage_radio(
            radio="zigbee",
            command="zha/network/backups/restore",
            data={"backup": backup},
            confirm=True,
        )

    assert out["success"] is True
    restored = core["zha/network/backups/restore"]
    assert [msg["backup"].as_dict()["network_info"] for msg in restored] == [
        backup["network_info"]
    ]


async def test_a_topology_scan_returns_without_an_answer(
    radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """Core starts the scan and never answers ``zha/topology/update``."""
    with patch.object(Topology, "scan", AsyncMock()) as scan:
        async with asyncio.timeout(5):
            out = await radio.ha_manage_radio(
                radio="zigbee", command="zha/topology/update"
            )

    assert out["success"] is True
    assert "goes unseen" in out["warnings"][0]
    scan.assert_awaited_once()


async def test_a_topology_scan_with_a_device_target_is_not_sent(
    radio: RadioTools, light_id: str
) -> None:
    with (
        patch.object(Topology, "scan", AsyncMock()) as scan,
        pytest.raises(ToolError) as exc,
    ):
        await radio.ha_manage_radio(
            radio="zigbee", command="zha/topology/update", device_id=light_id
        )

    assert "takes no data" in str(exc.value)
    scan.assert_not_called()


async def test_a_device_of_another_integration_is_not_a_zigbee_device(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    radio: RadioTools,
    zha_entry: MockConfigEntry,
) -> None:
    other = MockConfigEntry(domain="demo")
    other.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=other.entry_id, identifiers={("demo", "lamp")}
    )

    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zigbee", command="zha/device", device_id=device.id
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "not a ZHA Zigbee device" in error_of(exc)["message"]
