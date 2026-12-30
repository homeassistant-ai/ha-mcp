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
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.redaction import REDACTED_SET
from ha_mcp.tools.tools_radio import RadioTools

from .._command_faults import received
from .._tool_errors import error_body, error_of
from .._zha_core import COORDINATOR_IEEE, IEEE, set_up_zha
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


def _general(
    network: LightNetworkRadio, cluster_id: int, command: foundation.GeneralCommand
) -> list[Any]:
    return [
        request
        for header, request in network.requests_to(cluster_id)
        if header.frame_control.is_general and header.command_id == command
    ]


async def test_an_attribute_of_the_device_named_by_its_ieee_is_read(
    radio: RadioTools, network: LightNetworkRadio, zha_entry: MockConfigEntry
) -> None:
    """The light's On/Off attribute is read over the air and comes back."""
    out = await radio.ha_manage_radio(
        radio="zigbee",
        command="zha/devices/clusters/attributes/value",
        data={
            "ieee": IEEE,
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


async def test_permit_through_the_coordinator_says_its_events_were_dropped(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """Joining opens through the coordinator, named by its IEEE address. The
    command holds a subscription for its events, which listen=0 does not
    collect: the reply says so, and the subscription is closed."""
    with received(hass, "zha/devices/permit", "unsubscribe_events") as core:
        out = await radio.ha_manage_radio(
            radio="zigbee",
            command="zha/devices/permit",
            data={"ieee": COORDINATOR_IEEE, "duration": 30},
        )

    assert out["success"] is True
    assert "Pass listen=<seconds>" in out["warnings"][0]
    assert len(core["unsubscribe_events"]) == 1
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


async def test_a_topology_scan_core_has_not_answered_is_unverified(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """Core answers ``zha/topology/update`` when the scan is done (2026.12
    never does): once the wait ends it may be running, so the outcome is
    unverified."""
    done = asyncio.Event()
    with (
        patch.object(Topology, "scan", AsyncMock(side_effect=done.wait)) as scan,
        pytest.raises(ToolError) as exc,
    ):
        await radio.ha_manage_radio(
            radio="zigbee", command="zha/topology/update", timeout=1
        )
    done.set()
    await hass.async_block_till_done()

    assert error_of(exc)["code"] == "SERVICE_CALL_FAILED"
    assert error_body(exc)["status"] == "applied_but_unverified"
    scan.assert_awaited_once()


async def test_a_topology_scan_whose_connection_drops_may_have_started(
    radio: RadioTools, core_client: HomeAssistantClient, zha_entry: MockConfigEntry
) -> None:
    """A connection lost after the send leaves the scan's outcome unverified."""
    with (
        patch.object(
            core_client,
            "collect_ws_command",
            side_effect=HomeAssistantConnectionError("closed while waiting"),
        ),
        pytest.raises(ToolError) as exc,
    ):
        await radio.ha_manage_radio(radio="zigbee", command="zha/topology/update")

    assert error_of(exc)["code"] == "SERVICE_CALL_FAILED"
    assert error_body(exc)["status"] == "applied_but_unverified"


async def test_a_topology_scan_core_refuses_is_its_refusal(
    hass: HomeAssistant,
    read_only_client: HomeAssistantClient,
    zha_entry: MockConfigEntry,
) -> None:
    """Core refuses the scan at once, and its refusal comes back."""
    with (
        patch.object(Topology, "scan", AsyncMock()) as scan,
        pytest.raises(ToolError) as exc,
    ):
        await RadioTools(read_only_client).ha_manage_radio(
            radio="zigbee", command="zha/topology/update"
        )

    assert error_of(exc)["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"
    scan.assert_not_called()


async def test_a_topology_scan_with_data_is_refused_by_cores_schema(
    radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    with (
        patch.object(Topology, "scan", AsyncMock()) as scan,
        pytest.raises(ToolError) as exc,
    ):
        await radio.ha_manage_radio(
            radio="zigbee", command="zha/topology/update", data={"ieee": IEEE}
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    scan.assert_not_called()


async def test_a_redaction_placeholder_in_the_data_is_refused(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """A placeholder from a redacted read would become the group's name."""
    with received(hass, "zha/group/add") as core, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zigbee", command="zha/group/add", data={"group_name": REDACTED_SET}
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "group_name" in error_of(exc)["message"]
    assert core["zha/group/add"] == []


async def test_a_device_is_removed_through_zhas_service_with_confirm(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    """``zha.remove`` exists only as a service; it runs with confirm."""
    devices = dr.async_get(hass)
    assert (
        devices.async_get_device_by_identifier(("zha", IEEE), zha_entry.entry_id)
        is not None
    )

    with pytest.raises(ToolError):
        await radio.ha_manage_radio(
            radio="zigbee", command="zha.remove", data={"ieee": IEEE}
        )
    assert (
        devices.async_get_device_by_identifier(("zha", IEEE), zha_entry.entry_id)
        is not None
    )

    with received(hass, "call_service", "unsubscribe_events") as core:
        out = await radio.ha_manage_radio(
            radio="zigbee", command="zha.remove", data={"ieee": IEEE}, confirm=True
        )
        await hass.async_block_till_done()

    assert out["success"] is True
    # A service opens no subscription, and zha.remove returns no data.
    assert core["unsubscribe_events"] == []
    assert [msg["return_response"] for msg in core["call_service"]] == [False]
    assert (
        devices.async_get_device_by_identifier(("zha", IEEE), zha_entry.entry_id)
        is None
    )


def _device_kept(hass: HomeAssistant, zha_entry: MockConfigEntry) -> bool:
    devices = dr.async_get(hass)
    return (
        devices.async_get_device_by_identifier(("zha", IEEE), zha_entry.entry_id)
        is not None
    )


@pytest.mark.parametrize("command", ["zha.REMOVE", "zha.Set_Zigbee_Cluster_Attribute"])
async def test_a_confirm_listed_service_in_another_case_still_needs_confirm(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry, command: str
) -> None:
    """Core calls a service under any case of its name, so the confirm list
    matches it under any case too."""
    with received(hass, "call_service") as core, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zigbee", command=command, data={"ieee": IEEE}
        )

    assert "confirm=True" in error_of(exc)["message"]
    assert core["call_service"] == []
    assert _device_kept(hass, zha_entry)


async def test_a_service_in_another_case_runs_as_core_finds_it(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    out = await radio.ha_manage_radio(
        radio="zigbee", command="zha.REMOVE", data={"ieee": IEEE}, confirm=True
    )
    await hass.async_block_till_done()

    assert out["success"] is True
    assert not _device_kept(hass, zha_entry)


async def test_a_command_without_a_service_is_cores_to_refuse(
    hass: HomeAssistant, radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    with received(hass, "call_service") as core, pytest.raises(ToolError):
        await radio.ha_manage_radio(radio="zigbee", command="zha", data={})

    assert len(core["call_service"]) == 1
    assert _device_kept(hass, zha_entry)


async def test_the_listing_gives_the_integrations_services(
    radio: RadioTools, zha_entry: MockConfigEntry
) -> None:
    out = await radio.ha_manage_radio(radio="zigbee")

    assert "remove" in out["services"]["zha"]
