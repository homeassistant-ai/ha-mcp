"""Which sections ``ha_get_system_health`` returns, on real Home Assistant Core.

Every section reads Core: the health baseline is Core's ``system_health``,
the WebSocket-backed sections share one health connection, and
``config_check`` is Core's REST check. A section's command is held, dropped
or never answered by re-registering Core's own handler (``_command_faults``,
``_component_frames``, ``_tools_system_core``); Core still answers it.
Every test here also checks that the health connection is closed: one left
open fails the plugin's leftover-task check.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from unittest.mock import AsyncMock, patch

import pytest
import zigpy.types
import zigpy.zdo.types as zdo_t
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp import update_check
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.component_api import get_component_caps
from ha_mcp.tools.tools_system import SystemTools

from ._command_faults import arrival
from ._component_frames import held
from ._tools_system_core import answered_after, health_socket_dropped_on
from ._update_check_sources import PyPI
from ._update_check_sources import pypi as pypi
from ._zha_core import IEEE, set_up_zha, zigbee_network

# Each device's last packet. Tests that read a device's state also start the
# clock here: ZHA reports a device unheard for longer than its availability
# window as unavailable.
ZHA_PACKET_TIME = datetime(2026, 1, 1, tzinfo=UTC)
OPTIONAL_SECTIONS = (
    "repairs",
    "zha_network",
    "zwave_network",
    "thread_network",
    "matter_network",
    "integration_startup",
    "supervisor",
    "config_check",
    "dead_entities",
)


async def _health(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "system_health", {})


async def _set_up_repairs(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "repairs", {})


async def _set_up_config(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "config", {})


async def _set_up_thread(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "thread", {})


async def _set_up_zha(hass: HomeAssistant, extra_devices: int = 0) -> None:
    await _set_up_config(hass)
    network = zigbee_network()
    for n in range(extra_devices):
        extra = network.add_device(
            ieee=zigpy.types.EUI64(n.to_bytes(8, "little")),
            nwk=zigpy.types.NWK(0x1000 + n),
        )
        extra.node_desc = zdo_t.NodeDescriptor(logical_type=zdo_t.LogicalType.EndDevice)
    # Without a packet timestamp, ZHA renders the time of each read as last_seen.
    for device in network.devices.values():
        device.last_seen = ZHA_PACKET_TIME.timestamp()
    await set_up_zha(hass, network)


# Each WebSocket section, the integration that answers it and the command it
# sends first on the health connection (Z-Wave reads the config entries).
WS_SECTIONS: dict[str, tuple[Callable[[HomeAssistant], Awaitable[None]], str]] = {
    "repairs": (_set_up_repairs, "repairs/list_issues"),
    "zha_network": (_set_up_zha, "zha/devices"),
    "zwave_network": (_set_up_config, "config_entries/get"),
    "thread_network": (_set_up_thread, "thread/list_datasets"),
}


def _code(excinfo: pytest.ExceptionInfo[ToolError]) -> str:
    code: str = json.loads(str(excinfo.value))["error"]["code"]
    return code


@pytest.mark.parametrize("enabled", [True, False])
async def test_the_servers_own_update_status_is_relayed_when_there_is_one(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    pypi: PyPI,
    enabled: bool,
) -> None:
    await _health(hass)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setattr(update_check, "get_version", lambda: "7.8.0")
    if enabled:
        monkeypatch.delenv(update_check.DISABLE_ENV, raising=False)
    pypi.publish("ha-mcp", "7.9.0")

    result = await SystemTools(core_client).ha_get_system_health()

    if enabled:
        notice = result["ha_mcp_update"]
        assert (notice["current"], notice["latest"], notice["update_available"]) == (
            "7.8.0",
            "7.9.0",
            True,
        )
        assert pypi.asked == ["ha-mcp"]
    else:
        assert "ha_mcp_update" not in result
        assert not pypi.asked


async def test_a_bare_call_returns_the_baseline_and_no_section(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _health(hass)

    with patch.object(
        core_client, "check_config", AsyncMock(wraps=core_client.check_config)
    ) as check:
        result = await SystemTools(core_client).ha_get_system_health()

    assert result["success"] is True
    assert "health_info" in result
    assert not set(OPTIONAL_SECTIONS) & set(result)
    check.assert_not_awaited()


async def test_every_requested_section_is_returned(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Sections Core cannot serve here still come back, each with Core's
    answer: no Z-Wave or Matter entry, no Thread integration."""
    await _health(hass)
    await _set_up_repairs(hass)
    await _set_up_config(hass)
    requested = (
        "repairs",
        "zwave_network",
        "thread_network",
        "matter_network",
        "integration_startup",
        "config_check",
    )

    with patch.object(
        core_client, "check_config", AsyncMock(wraps=core_client.check_config)
    ) as check:
        result = await SystemTools(core_client).ha_get_system_health(
            include=list(requested)
        )

    assert {s for s in OPTIONAL_SECTIONS if s in result} == set(requested)
    assert result["repairs"] == {"issues": [], "count": 0}
    assert result["zwave_network"]["error"] == "No enabled Z-Wave JS config entry found"
    assert result["thread_network"]["dataset_count"] == 0
    assert result["matter_network"] == {"error": "No enabled Matter config entry found"}
    assert "integrations" in result["integration_startup"]
    assert "result" in result["config_check"]
    check.assert_awaited_once()


async def test_only_the_requested_sections_are_read(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _health(hass)
    await _set_up_repairs(hass)

    result = await SystemTools(core_client).ha_get_system_health(include=["repairs"])

    assert {s for s in OPTIONAL_SECTIONS if s in result} == {"repairs"}


@pytest.mark.freeze_time(ZHA_PACKET_TIME, tick=True)
async def test_zha_network_summarises_each_devices_signal(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _health(hass)
    await _set_up_zha(hass)

    zha = (
        await SystemTools(core_client).ha_get_system_health(include=["zha_network"])
    )["zha_network"]

    device = next(d for d in zha["devices"] if d["ieee"] == IEEE)
    assert (device["lqi"], device["rssi"]) == (200, -45)
    assert zha["count"] == zha["total_count"] == len(zha["devices"])


@pytest.mark.freeze_time(ZHA_PACKET_TIME, tick=True)
async def test_zha_network_full_returns_zhas_whole_device(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await _health(hass)
    await _set_up_zha(hass)
    tools = SystemTools(component_core_client)

    native = await component_core_client.run_ws_command({"type": "zha/devices"})
    summary = (await tools.ha_get_system_health(include=["zha_network"]))["zha_network"]
    full = (await tools.ha_get_system_health(include=["zha_network_full"]))[
        "zha_network"
    ]

    assert full["devices"] == native
    assert full["config_entry"] == summary["config_entry"]
    summary_device = next(d for d in summary["devices"] if d["ieee"] == IEEE)
    full_device = next(d for d in full["devices"] if d["ieee"] == IEEE)
    assert set(full_device) > set(summary_device)
    assert summary_device["nwk"] == full_device["nwk"]
    assert (summary_device["lqi"], summary_device["rssi"]) == (200, -45)
    assert not any(isinstance(v, (dict, list)) for v in summary_device.values())


@pytest.mark.freeze_time(ZHA_PACKET_TIME, tick=True)
async def test_without_the_component_the_full_zha_view_keeps_whole_devices(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _health(hass)
    await _set_up_zha(hass)

    native = await core_client.run_ws_command({"type": "zha/devices"})
    result = await SystemTools(core_client).ha_get_system_health(
        include=["zha_network_full"]
    )

    assert result["zha_network"]["devices"] == native


@pytest.mark.parametrize("include", ["zha_network", "zha_network_full"])
async def test_a_large_zha_network_says_how_much_of_it_is_shown(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, include: str
) -> None:
    """An agent must not take a capped device list for the whole network."""
    await _health(hass)
    await _set_up_zha(hass, extra_devices=60)
    native = await component_core_client.run_ws_command({"type": "zha/devices"})

    zha = (
        await SystemTools(component_core_client).ha_get_system_health(include=[include])
    )["zha_network"]

    assert zha["truncated"] is True
    assert zha["count"] == len(zha["devices"]) < zha["total_count"]
    assert zha["total_count"] == len(native)
    assert "command='zha/devices'" in zha["hint"]


async def test_ws_sections_run_at_the_same_time(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core answers repairs only once the startup read has arrived, which a
    serial fetch sends only after repairs was answered."""
    await _health(hass)
    await _set_up_repairs(hass)

    async with answered_after(
        hass, "repairs/list_issues", "integration/setup_info", monkeypatch
    ):
        result = await SystemTools(core_client).ha_get_system_health(
            include=["repairs", "integration_startup"]
        )

    assert "error" not in result["repairs"]
    assert "integrations" in result["integration_startup"]


@pytest.mark.usefixtures("mock_async_zeroconf")
@pytest.mark.parametrize("section", list(WS_SECTIONS))
async def test_an_unanswered_section_reports_its_error_beside_its_siblings(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
) -> None:
    set_up, command = WS_SECTIONS[section]
    await _health(hass)
    await set_up(hass)
    # Asked before, as in a running server: it reads the config entries too.
    assert await get_component_caps(core_client) is None

    async with held(hass, command, monkeypatch):
        result = await SystemTools(core_client).ha_get_system_health(
            include=[section, "integration_startup"]
        )

    assert result["success"] is True
    assert result[section]["error"]
    assert "integrations" in result["integration_startup"]


@pytest.mark.usefixtures("mock_async_zeroconf")
@pytest.mark.parametrize("section", list(WS_SECTIONS))
async def test_a_dropped_health_connection_fails_the_call_instead_of_one_section(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    section: str,
) -> None:
    """Once the connection is gone every section is blind: the call fails
    with the cause rather than answer with sections that saw nothing."""
    set_up, command = WS_SECTIONS[section]
    await _health(hass)
    await set_up(hass)
    assert await get_component_caps(core_client) is None

    with (
        health_socket_dropped_on(hass, command, monkeypatch),
        pytest.raises(ToolError) as excinfo,
    ):
        await SystemTools(core_client).ha_get_system_health(include=[section])

    assert _code(excinfo) == "CONNECTION_FAILED"


async def test_a_config_check_with_no_answer_fails_the_call(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _health(hass)

    with (
        patch.object(
            core_client,
            "check_config",
            AsyncMock(side_effect=HomeAssistantConnectionError("rest dead")),
        ),
        pytest.raises(ToolError) as excinfo,
    ):
        await SystemTools(core_client).ha_get_system_health(include=["config_check"])

    assert _code(excinfo) == "CONNECTION_FAILED"


async def test_a_cancelled_call_unwinds_instead_of_returning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cancelled request must not come back as a result with the
    cancellation folded into a section."""
    await _health(hass)
    await _set_up_repairs(hass)
    tools = SystemTools(core_client)

    async with held(hass, "repairs/list_issues", monkeypatch):
        with arrival(hass, "repairs/list_issues") as arrived:
            call = asyncio.ensure_future(
                tools.ha_get_system_health(include=["repairs"])
            )
            async with asyncio.timeout(5):
                await arrived.wait()
            call.cancel()
            await asyncio.wait([call])
            assert call.cancelled()


# --- without the health baseline ---------------------------------------------
# Core's ``system_health`` is not set up, so Core refuses the baseline read.


async def test_without_the_health_baseline_config_check_still_returns(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _set_up_config(hass)
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command({"type": "system_health/info"})

    result = await SystemTools(core_client).ha_get_system_health(
        include=["config_check"]
    )

    assert result["success"] is True
    assert result["baseline_available"] is False
    assert "result" in result["config_check"]
    # Core's refusal of the baseline, not a sentence of the tool's own.
    reason = str(refused.value)
    assert any(reason in w for w in result["warnings"])
    assert not any("baseline unavailable" in w for w in result["warnings"])


async def test_without_the_health_baseline_ws_sections_say_they_need_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _set_up_config(hass)
    ws_sections = ("repairs", "thread_network", "matter_network")

    result = await SystemTools(core_client).ha_get_system_health(
        include=[*ws_sections, "config_check"]
    )

    assert result["success"] is True
    assert "result" in result["config_check"]
    for section in ws_sections:
        assert "system_health WebSocket" in result[section]["error"]


async def test_without_the_health_baseline_a_call_needing_it_fails(
    core_client: HomeAssistantClient,
) -> None:
    """Nothing requested can be served without the baseline, so a success
    would be empty."""
    with pytest.raises(ToolError):
        await SystemTools(core_client).ha_get_system_health(include=["repairs"])
