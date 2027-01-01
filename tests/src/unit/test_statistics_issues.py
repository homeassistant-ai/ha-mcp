"""A statistics repair is listed with what Core found, and can be fixed from it.

Core raises its sensor statistics repairs not fixable: the Repairs page opens a
dialog of the frontend for them. Core's recorder raises the repair here, from a
stored statistic and the sensor's state, and the repair's own ``data`` names the
issue and both units.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_logs_manage import LogsManageTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.tools.tools_system import SystemTools

# The recorder sets its database up before ``hass`` starts.
pytestmark = pytest.mark.usefixtures("recorder_mock")

POWER = "sensor.power"


@pytest.fixture
async def repairs(hass: HomeAssistant) -> None:
    for domain in ("system_health", "repairs", "llm", "config", "sensor"):
        assert await async_setup_component(hass, domain, {})


async def _manage(client: HomeAssistantClient, action: str, data: Any = None) -> None:
    result = await LogsManageTools(client).ha_manage_logs(action=action, data=data)
    assert result["success"] is True


async def _refresh(hass: HomeAssistant, client: HomeAssistantClient) -> None:
    await async_wait_recording_done(hass)
    await _manage(client, "recorder/update_statistics_issues")
    await async_wait_recording_done(hass)


async def _units_changed(hass: HomeAssistant, client: HomeAssistantClient) -> str:
    """A statistic stored in m³ of a sensor that now measures W; Core's recorder
    compares the two and raises the repair."""
    metadata = {
        "source": "recorder",
        "statistic_id": POWER,
        "name": None,
        "has_sum": False,
        "mean_type": 1,
        "unit_class": "volume",
        "unit_of_measurement": "m³",
    }
    start = datetime(2024, 1, 1, tzinfo=UTC).isoformat()
    await _manage(
        client,
        "recorder/import_statistics",
        {"metadata": metadata, "stats": [{"start": start, "mean": 1.0}]},
    )
    state = {
        "unit_of_measurement": "W",
        "device_class": "power",
        "state_class": "measurement",
    }
    hass.states.async_set(POWER, "5", state)
    await _refresh(hass, client)
    return f"units_changed_{POWER}"


async def _health(client: HomeAssistantClient) -> dict[str, dict[str, Any]]:
    """The repairs ``ha_get_system_health`` lists, by issue id."""
    result = await SystemTools(client).ha_get_system_health(include=["repairs"])
    return {issue["issue_id"]: issue for issue in result["repairs"]["issues"]}


async def _overview(client: HomeAssistantClient) -> dict[str, dict[str, Any]]:
    """The repairs ``ha_get_overview`` lists, by issue id."""
    tools = SearchTools(client, SmartSearchTools(client=client))
    result = await tools.ha_get_overview(fields=["repairs"])
    return {issue["issue_id"]: issue for issue in result["repairs"]}


@pytest.mark.parametrize("_repairs", [_health, _overview])
async def test_a_statistics_repair_can_be_fixed_from_what_it_lists(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    _repairs: Any,
) -> None:
    """The units the repair names are the ones Core's own fix command takes."""
    issue_id = await _units_changed(hass, component_core_client)
    found = (await _repairs(component_core_client))[issue_id]["data"]

    assert (found["state_unit"], found["metadata_unit"]) == ("W", "m³")
    await _manage(
        component_core_client,
        "recorder/update_statistics_metadata",
        {
            "statistic_id": found["statistic_id"],
            "unit_of_measurement": found["state_unit"],
            "unit_class": found["state_unit_class"],
        },
    )
    await _refresh(hass, component_core_client)

    assert issue_id not in await _repairs(component_core_client)
