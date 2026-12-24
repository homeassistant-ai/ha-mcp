"""``ha_get_system_health`` reads what the System information dialog and the
Integration startup dialog read.

The labels, names and setup times are Core's own: a real ``hass`` with
Core's frontend serves them. Core records setup times only while it starts.
Core's own ``hassio`` integration answers the Supervisor reads, in front of the
stand-in Supervisor of ``_tools_addons_core``.
"""

from pathlib import Path

import pytest
from aiohasupervisor.models.homeassistant import HomeAssistantStats
from aiohasupervisor.models.resolution import ResolutionInfo, UnhealthyReason
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantCommandError
from ha_mcp.tools.helpers import core_error_message
from ha_mcp.tools.tools_system import SystemTools

from ._tools_addons_core import Supervisor
from ._tools_addons_core import core_supervisor as core_supervisor
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app


async def _set_up_frontend(hass: HomeAssistant, tmp_path: Path) -> None:
    """Core's system_health and frontend. Lovelace, which the frontend sets up,
    reports health info that Core labels. The development-repo path keeps the
    frontend off its package files."""
    assert await async_setup_component(hass, "system_health", {})
    config = {"frontend": {"development_repo": str(tmp_path)}}
    assert await async_setup_component(hass, "frontend", config)


async def test_health_keys_carry_the_labels_the_dialog_shows(
    hass: HomeAssistant, core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    await _set_up_frontend(hass, tmp_path)

    result = await SystemTools(core_client).ha_get_system_health()

    lovelace = result["health_info"]["lovelace"]
    assert lovelace["name"] == "Dashboards"
    assert lovelace["labels"]["mode"] == "Mode"
    assert set(lovelace["labels"]) <= set(lovelace["info"])
    assert "warnings" not in result


async def test_unreadable_labels_leave_raw_keys_and_a_warning(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "system_health", {})
    assert await async_setup_component(hass, "lovelace", {})

    result = await SystemTools(core_client).ha_get_system_health()

    assert "labels" not in result["health_info"]["lovelace"]
    assert any("labels could not be read" in w for w in result["warnings"])


async def test_integration_startup_lists_setup_times_slowest_first(
    hass: HomeAssistant, core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    hass.set_state(CoreState.starting)
    await _set_up_frontend(hass, tmp_path)
    hass.set_state(CoreState.running)

    result = await SystemTools(core_client).ha_get_system_health(
        include="integration_startup"
    )

    startup = result["integration_startup"]
    seconds = [setup["seconds"] for setup in startup["integrations"]]
    assert startup["count"] == len(seconds) > 0
    assert seconds == sorted(seconds, reverse=True)
    names = {s["domain"]: s.get("name") for s in startup["integrations"]}
    assert names["frontend"] == "Home Assistant frontend"


async def test_without_hassio_the_section_carries_cores_refusal(
    hass: HomeAssistant, core_client: HomeAssistantClient, tmp_path: Path
) -> None:
    """Core serves its Supervisor relay only with hassio loaded; the section
    says what Core answered instead of a sentence of its own."""
    await _set_up_frontend(hass, tmp_path)
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(
            {"type": "supervisor/api", "endpoint": "/resolution/info", "method": "get"}
        )

    result = await SystemTools(core_client).ha_get_system_health(include="supervisor")

    assert result["supervisor"] == {
        "error": core_error_message(refused.value),
        "error_code": refused.value.code,
    }


async def test_supervisor_reads_resolution_and_both_container_stats(
    hass: HomeAssistant,
    core_supervisor: Supervisor,
    core_client: HomeAssistantClient,
    tmp_path: Path,
) -> None:
    await _set_up_frontend(hass, tmp_path)
    resolution = ResolutionInfo(
        unsupported=[],
        unhealthy=[UnhealthyReason.DOCKER],
        issues=[],
        checks=[],
        suggestions=[],
    )
    core_supervisor.answer("GET", "/resolution/info", resolution.to_dict())
    core_stats = HomeAssistantStats(
        cpu_percent=3.5,
        memory_usage=0,
        memory_limit=1024,
        memory_percent=0,
        network_rx=0,
        network_tx=0,
        blk_read=0,
        blk_write=0,
    )
    core_supervisor.answer("GET", "/core/stats", core_stats.to_dict())
    core_supervisor.refuse("GET", "/supervisor/stats", "Unknown error", status=500)

    result = await SystemTools(core_client).ha_get_system_health(include="supervisor")

    section = result["supervisor"]
    assert section["resolution"]["unhealthy"] == ["docker"]
    assert section["core_stats"]["cpu_percent"] == 3.5
    assert "Not available" in section["supervisor_stats"]["error"]


async def test_a_refused_resolution_read_stays_inside_the_supervisor_section(
    hass: HomeAssistant,
    core_supervisor: Supervisor,
    core_client: HomeAssistantClient,
    tmp_path: Path,
) -> None:
    """An unhealthy Supervisor refusing one read costs that read, not the
    health result or the other Supervisor reads."""
    await _set_up_frontend(hass, tmp_path)
    core_supervisor.refuse("GET", "/resolution/info", "Unknown error", status=500)
    core_stats = HomeAssistantStats(
        cpu_percent=3.5,
        memory_usage=0,
        memory_limit=1024,
        memory_percent=0,
        network_rx=0,
        network_tx=0,
        blk_read=0,
        blk_write=0,
    )
    core_supervisor.answer("GET", "/core/stats", core_stats.to_dict())
    core_supervisor.refuse("GET", "/supervisor/stats", "Unknown error", status=500)

    result = await SystemTools(core_client).ha_get_system_health(include="supervisor")

    section = result["supervisor"]
    assert "Not available" in section["resolution"]["error"]
    assert section["core_stats"]["cpu_percent"] == 3.5
    assert "health_info" in result
