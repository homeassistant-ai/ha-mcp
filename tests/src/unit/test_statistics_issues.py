"""Statistics repairs carry the frontend's text and fixes.

Core raises its sensor statistics repairs without a description and not
fixable; the frontend's Repairs page opens its statistics dialog for them. The
repairs here are raised the way Core's sensor recorder raises them, and the
text and fixes come from the installed frontend through the component.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import statistics_issues
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.tools.tools_system import SystemTools

from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._client_spies import sent_commands
from ._component_frames import pooled

pytestmark = pytest.mark.usefixtures("fresh_card_state")

_UNITS = {
    "statistic_id": "sensor.power",
    "state_unit": "W",
    "metadata_unit": "kW",
    "supported_unit": "W, kW",
    "state_unit_class": "power",
}


@pytest.fixture
async def repairs(hass: HomeAssistant) -> None:
    for domain in ("system_health", "repairs", "llm", "config"):
        assert await async_setup_component(hass, domain, {})


def _raise(hass: HomeAssistant, issue_type: str, data: dict[str, Any]) -> str:
    """A repair as Core's sensor recorder raises it (``refresh_issues``)."""
    issue_id = f"{issue_type}_{data['statistic_id']}"
    ir.async_create_issue(
        hass,
        "sensor",
        issue_id,
        data=data | {"issue_type": issue_type},
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=issue_type,
        translation_placeholders=data,
    )
    return issue_id


def _rows(issues: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {issue["issue_id"]: issue for issue in issues}


async def _health(client: HomeAssistantClient) -> tuple[dict[str, Any], list[str]]:
    """The repairs section, and the commands it sent over the component socket."""
    with sent_commands(await pooled(client)) as spy:
        result = await SystemTools(client).ha_get_system_health(include="repairs")
    return result, [call.args[0] for call in spy.call_args_list]


async def test_a_statistics_repair_carries_the_dialogs_text_and_fixes(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """A unit change offers the dialog's two choices, each the command the
    dialog sends and its text; the description is filled from the data."""
    issue_id = _raise(hass, "units_changed", _UNITS)

    result, sent = await _health(component_core_client)

    assert sent.count(statistics_issues.WS_STATISTICS_ISSUES) == 1
    row = _rows(result["repairs"]["issues"])[issue_id]
    assert "description" not in row  # Core's answer has none
    fix = row["statistics_issue"]
    assert "'kW'" in fix["description"] and "'W'" in fix["description"]
    assert fix["title"]
    update, clear = fix["fixes"]
    assert update | {"label": None} == {
        "tool": "ha_manage_logs",
        "action": "recorder/update_statistics_metadata",
        "data": {
            "statistic_id": "sensor.power",
            "unit_of_measurement": "W",
            "unit_class": "power",
        },
        "label": None,
    }
    assert "'kW'" in update["label"] and "{" not in update["label"]
    assert clear["action"] == "recorder/clear_statistics"
    assert clear["data"] == {"statistic_ids": ["sensor.power"]}
    assert clear["label"]
    assert "warnings" not in result


async def test_the_shared_dialog_offers_its_one_fix(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """The other types open the shared dialog, whose only fix clears the
    statistic; the overview's rows carry it too."""
    mean = _raise(
        hass,
        "mean_type_changed",
        {"statistic_id": "sensor.wind", "metadata_mean_type": 1, "state_mean_type": 2},
    )
    removed = _raise(hass, "state_class_removed", {"statistic_id": "sensor.old"})

    tools = SearchTools(
        component_core_client, SmartSearchTools(client=component_core_client)
    )
    result = await tools.ha_get_overview(fields=["repairs", "warnings"])

    rows = _rows(result["repairs"])
    for issue_id, statistic_id in ((mean, "sensor.wind"), (removed, "sensor.old")):
        assert rows[issue_id]["statistics_issue"]["fixes"] == [
            {
                "tool": "ha_manage_logs",
                "action": "recorder/clear_statistics",
                "data": {"statistic_ids": [statistic_id]},
            }
        ]
    assert "'1'" in rows[mean]["statistics_issue"]["description"]
    assert "warnings" not in result


async def test_other_repairs_are_left_as_core_gives_them(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """Without a sensor repair the component's statistics command is not sent."""
    ir.async_create_issue(
        hass,
        "homeassistant",
        "probe",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_yaml",
        translation_placeholders={"domain": "probe", "integration_title": "Probe"},
    )

    result, sent = await _health(component_core_client)

    assert "statistics_issue" not in result["repairs"]["issues"][0]
    assert statistics_issues.WS_STATISTICS_ISSUES not in sent


async def test_a_frontend_without_the_dialogs_says_so(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(statistics_issues, "_TYPES_MARKER", '"no-such-type"')
    issue_id = _raise(hass, "units_changed", _UNITS)

    result, _ = await _health(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])
