"""The radio sections of ``ha_get_system_health`` on real Home Assistant Core.

Core's own integrations answer every command. The Z-Wave JS server connection,
the zigpy radio and the Matter server client stand in for the hardware.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components import matter as matter_integration
from homeassistant.config_entries import (
    SOURCE_IGNORE,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component
from matter_server.common.const import SCHEMA_VERSION
from matter_server.common.models import (
    NetworkTopology,
    NetworkTopologyConnection,
    NetworkTopologyNode,
    ServerInfoMessage,
)
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.model.version import VersionInfo

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantCommandError
from ha_mcp.redaction import REDACTED_SET
from ha_mcp.tools.component_config_entries import (
    SCRUB_DEGRADED_WARNING,
    WS_CONFIG_ENTRIES,
)
from ha_mcp.tools.system_health_sections import MATTER_TOPOLOGY_LIMIT
from ha_mcp.tools.tools_radio import RadioTools
from ha_mcp.tools.tools_system import SystemTools

from ._command_faults import received, remove_commands
from ._zha_core import set_up_zha, zigbee_network
from ._zwave_js import (
    HOME_ID,
    NODE_ID,
    node_state,
    set_up_zwave_js,
    zwave_js_server_connection,
)

# The first Matter server schema that serves the network topology.
TOPOLOGY_SCHEMA_VERSION = 13


@pytest.fixture(autouse=True)
async def _core_commands(hass: HomeAssistant) -> None:
    """Core's ``system_health`` baseline and its ``config_entries/get``."""
    assert await async_setup_component(hass, "system_health", {})
    assert await async_setup_component(hass, "config", {})


async def _section(client: HomeAssistantClient, name: str) -> dict[str, Any]:
    result = await SystemTools(client).ha_get_system_health(include=[name])
    section: dict[str, Any] = result[name]
    return section


async def test_zwave_network_reports_the_client_and_moves_the_nodes_out(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with zwave_js_server_connection(node_state([])) as server:
        await set_up_zwave_js(hass)
        # What Core reads for the status: the connection's own attributes, the
        # server's version message and its answer to ``controller.get_state``.
        server.version = VersionInfo(
            driver_version="15.0.0",
            server_version="3.0.0",
            home_id=HOME_ID,
            min_schema_version=0,
            max_schema_version=44,
        )
        server.ws_server_url = "ws://test.org"
        server.server_logging_enabled = False
        server.async_send_command.return_value = {
            "state": {
                "homeId": HOME_ID,
                "ownNodeId": 1,
                "inclusionState": 0,
                "status": 0,
            }
        }

        zwave = await _section(component_core_client, "zwave_network")

    assert "error" not in zwave
    assert zwave["config_entry"]["state"] == "loaded"
    assert zwave["client"]["state"] == "connected"
    assert "nodes" not in zwave["controller"]
    assert [node["node_id"] for node in zwave["nodes"]] == [NODE_ID]
    assert zwave["nodes"][0]["ready"] is True
    assert (zwave["count"], zwave["total_count"]) == (1, 1)


@pytest.mark.parametrize("disabled", [True, False])
async def test_zwave_network_asks_for_no_status_once_its_entry_is_unloaded(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, disabled: bool
) -> None:
    """Core keeps the Z-Wave JS commands after the entry unloads, and refuses
    them for an entry that is not loaded."""
    with zwave_js_server_connection(node_state([])):
        entry = await set_up_zwave_js(hass)
        if disabled:
            await hass.config_entries.async_set_disabled_by(
                entry.entry_id, ConfigEntryDisabler.USER
            )
        else:
            await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        with received(hass, "zwave_js/network_status") as calls:
            zwave = await _section(component_core_client, "zwave_network")

    assert not calls["zwave_js/network_status"]
    assert "error" not in zwave
    assert ("config_entry" in zwave) is not disabled
    assert (zwave["nodes"], zwave["count"], zwave["total_count"]) == ([], 0, 0)


def _assert_no_mcp_warnings(caplog: pytest.LogCaptureFixture) -> None:
    assert not [
        r
        for r in caplog.records
        if r.name.startswith("ha_mcp") and r.levelno >= logging.WARNING
    ]


async def test_zha_network_is_quiet_on_a_home_without_zha(
    component_core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    zha = await _section(component_core_client, "zha_network")

    assert zha == {"devices": [], "count": 0, "total_count": 0}
    _assert_no_mcp_warnings(caplog)


async def test_zha_network_reads_no_devices_from_an_entry_that_is_not_loaded(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An agent must not read the empty list as a network without devices."""
    MockConfigEntry(domain="zha").add_to_hass(hass)

    result = await SystemTools(component_core_client).ha_get_system_health(
        include=["zha_network"]
    )
    listing = await RadioTools(component_core_client).ha_manage_radio(radio="zigbee")

    zha = result["zha_network"]
    assert "error" not in zha
    assert zha["config_entry"]["state"] == "not_loaded"
    assert listing["entries"]["zha"] == [zha["config_entry"]]
    assert (zha["devices"], zha["count"], zha["total_count"]) == ([], 0, 0)
    assert "warnings" not in result
    _assert_no_mcp_warnings(caplog)


async def test_zha_network_skips_ignored_entries_and_keeps_the_loaded_radio(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    MockConfigEntry(domain="zha", source=SOURCE_IGNORE).add_to_hass(hass)
    entry = await set_up_zha(hass, zigbee_network())

    zha = await _section(component_core_client, "zha_network")
    listing = await RadioTools(component_core_client).ha_manage_radio(radio="zigbee")

    ignored, loaded = listing["entries"]["zha"]
    assert ignored["source"] == SOURCE_IGNORE
    assert zha["config_entry"] == loaded
    assert loaded["entry_id"] == entry.entry_id
    assert zha["devices"]


async def test_zha_reads_only_the_first_enabled_entry_even_if_another_is_loaded(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    first = MockConfigEntry(domain="zha")
    first.add_to_hass(hass)
    await set_up_zha(hass, zigbee_network())

    with received(
        hass, WS_CONFIG_ENTRIES, "config_entries/get", "zha/devices"
    ) as calls:
        zha = await _section(component_core_client, "zha_network")

    [request] = calls[WS_CONFIG_ENTRIES]
    assert request["domain"] == "zha"
    assert request["first_enabled"] is True
    assert not calls["config_entries/get"]
    assert not calls["zha/devices"]
    assert zha["config_entry"]["entry_id"] == first.entry_id
    assert zha["config_entry"]["state"] != "loaded"
    assert zha["devices"] == []


async def test_zha_setup_retry_keeps_the_reason_but_withholds_option_values(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, redact_on: None
) -> None:
    # Core gets supports_options from the registered flow handler. Adding an
    # entry directly bypasses the normal import of ZHA's handler.
    integration = await async_get_integration(hass, "zha")
    await integration.async_get_platform("config_flow")
    MockConfigEntry(
        domain="zha",
        state=ConfigEntryState.SETUP_RETRY,
        reason="Radio disconnected",
        options={"default_transition": 3},
    ).add_to_hass(hass)

    listing = await RadioTools(component_core_client).ha_manage_radio(radio="zigbee")
    result = await SystemTools(component_core_client).ha_get_system_health(
        include=["zha_network"]
    )

    [entry] = listing["entries"]["zha"]
    assert entry["supports_options"] is True
    assert entry["options"] == {"default_transition": REDACTED_SET}
    assert result["zha_network"]["config_entry"] == entry
    assert entry["reason"] == "Radio disconnected"
    for response in (listing, result):
        assert any("redact_secrets" in warning for warning in response["warnings"])


async def test_disabling_zha_leaves_its_device_command_registered_but_unused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = await set_up_zha(hass, zigbee_network())
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    caplog.clear()

    with received(hass, "zha/devices") as calls:
        result = await SystemTools(component_core_client).ha_get_system_health(
            include=["zha_network_full"]
        )

    assert not calls["zha/devices"]
    assert result["zha_network"] == {"devices": [], "count": 0, "total_count": 0}
    _assert_no_mcp_warnings(caplog)


async def test_loaded_zha_keeps_cores_refusal_and_the_entry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A missing command on a loaded entry is a real failure."""
    entry = await set_up_zha(hass, zigbee_network())
    remove_commands(hass, "zha/devices")
    with pytest.raises(HomeAssistantCommandError) as refused:
        await component_core_client.run_ws_command({"type": "zha/devices"})

    zha = await _section(component_core_client, "zha_network")

    assert zha["error_code"] == refused.value.code
    assert zha["error"] == str(refused.value)
    assert zha["config_entry"]["entry_id"] == entry.entry_id


async def test_failed_component_entry_read_does_not_bypass_zha_selection(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_zha(hass, zigbee_network())
    remove_commands(hass, WS_CONFIG_ENTRIES)

    with (
        received(hass, "config_entries/get", "zha/devices") as calls,
        pytest.raises(ToolError, match=WS_CONFIG_ENTRIES),
    ):
        await _section(component_core_client, "zha_network")

    assert not calls["config_entries/get"]
    assert not calls["zha/devices"]


async def test_without_the_component_zha_keeps_its_direct_device_read(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """No entry selection on the frozen route, and the result says so."""
    await set_up_zha(hass, zigbee_network())

    with received(hass, "config_entries/get", "zha/devices") as calls:
        result = await SystemTools(core_client).ha_get_system_health(
            include=["zha_network"]
        )

    zha = result["zha_network"]
    assert not any(m.get("domain") == "zha" for m in calls["config_entries/get"])
    assert len(calls["zha/devices"]) == 1
    assert zha["devices"]
    assert "config_entry" not in zha
    assert any("ha_mcp_tools" in warning for warning in result["warnings"])


@pytest.mark.parametrize("has_entry", [True, False])
async def test_unscrubbed_zha_options_are_flagged_on_both_zha_reads(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, has_entry: bool
) -> None:
    """Options the component could not scrub of secrets carry a warning."""
    path = Path(hass.config.path("secrets.yaml"))
    await hass.async_add_executor_job(path.write_text, "token: [unclosed\n")
    if has_entry:
        MockConfigEntry(domain="zha").add_to_hass(hass)

    listing = await RadioTools(component_core_client).ha_manage_radio(radio="zigbee")
    health = await SystemTools(component_core_client).ha_get_system_health(
        include=["zha_network"]
    )

    for response in (listing, health):
        assert (SCRUB_DEGRADED_WARNING in response.get("warnings", [])) is has_entry


@pytest.fixture
def matter_server() -> Iterator[MagicMock]:
    """The Matter server client, as Core's ``matter_client`` fixture mocks it."""
    with patch.object(
        matter_integration, "MatterClient", autospec=True
    ) as client_class:
        client = client_class.return_value

        async def listen(init_ready: asyncio.Event | None) -> None:
            if init_ready is not None:
                init_ready.set()
            await asyncio.Event().wait()

        client.connect = AsyncMock()
        client.check_node_update = AsyncMock(return_value=None)
        client.start_listening = AsyncMock(side_effect=listen)
        client.server_info = ServerInfoMessage(
            fabric_id=12341234,
            compressed_fabric_id=1234,
            schema_version=TOPOLOGY_SCHEMA_VERSION,
            sdk_version="2022.11.1",
            wifi_credentials_set=True,
            thread_credentials_set=True,
            min_supported_schema_version=SCHEMA_VERSION,
            bluetooth_enabled=False,
        )
        yield client


async def _set_up_matter(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(domain="matter", data={"url": "ws://localhost:5580/ws"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _topology(node_count: int) -> NetworkTopology:
    """Thread nodes, the last one offline, each linked to the first."""
    nodes = [
        NetworkTopologyNode(
            id=str(node_id),
            kind="matter",
            network_type="thread",
            node_id=node_id,
            role="router",
            available=node_id != node_count,
        )
        for node_id in range(1, node_count + 1)
    ]
    connections = [
        NetworkTopologyConnection(
            source=node.id, target="1", network="thread", strength="strong"
        )
        for node in nodes[1:]
    ]
    return NetworkTopology(
        collected_at=1767888000000, nodes=nodes, connections=connections
    )


async def test_matter_network_forwards_the_entry_and_the_topology(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    matter_server: MagicMock,
) -> None:
    entry = await _set_up_matter(hass)
    matter_server.get_network_topology = AsyncMock(return_value=_topology(3))

    matter = await _section(component_core_client, "matter_network")

    assert matter["config_entry"]["entry_id"] == entry.entry_id
    assert matter["config_entry"]["state"] == "loaded"
    assert matter["config_entry"]["supports_options"] is False
    topology = matter["topology"]
    assert topology["collected_at"] == 1767888000000
    assert (topology["node_count"], topology["connection_count"]) == (3, 2)
    assert [node["available"] for node in topology["nodes"]] == [True, True, False]
    assert all("ha_device_id" in node for node in topology["nodes"])
    assert "truncated" not in topology


async def test_matter_network_caps_nodes_and_connections(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    matter_server: MagicMock,
) -> None:
    await _set_up_matter(hass)
    total = MATTER_TOPOLOGY_LIMIT + 10
    matter_server.get_network_topology = AsyncMock(return_value=_topology(total))

    topology = (await _section(component_core_client, "matter_network"))["topology"]

    assert len(topology["nodes"]) == len(topology["connections"]) == 50
    assert (topology["node_count"], topology["connection_count"]) == (total, total - 1)
    assert topology["truncated"] is True


async def test_matter_network_keeps_the_entry_when_the_server_has_no_topology(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    matter_server: MagicMock,
) -> None:
    matter_server.server_info.schema_version = TOPOLOGY_SCHEMA_VERSION - 1
    entry = await _set_up_matter(hass)

    matter = await _section(component_core_client, "matter_network")

    assert matter["config_entry"]["entry_id"] == entry.entry_id
    assert "does not support network topology" in matter["topology"]["error"]


async def test_matter_network_skips_a_disabled_entry(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    MockConfigEntry(domain="matter", disabled_by=ConfigEntryDisabler.USER).add_to_hass(
        hass
    )

    matter = await _section(component_core_client, "matter_network")

    assert matter == {}
