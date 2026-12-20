"""Statistics repairs carry the frontend's text and fixes.

Core raises its sensor statistics repairs without a description and not
fixable; the frontend's Repairs page opens its statistics dialog for them. The
repairs here are raised the way Core's sensor recorder raises them, and the
text and fixes come from the installed frontend through the component.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import hass_frontend
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import card_definitions, statistics_issues
from custom_components.ha_mcp_tools.frontend_build import FrontendBuild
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


_STATISTICS = "ui.panel.config.tools.tabs.statistics."


def _translations(language: str) -> dict[str, str]:
    """The installed frontend's config translations."""
    translations = hass_frontend.where() / "static" / "translations" / "config"
    [path] = translations.glob(f"{language}-[0-9a-f]*.json")
    return json.loads(path.read_text("utf-8"))


def _frontend(language: str, key: str) -> str:
    """The installed frontend's ``ui.panel.config.tools.tabs.statistics.<key>``."""
    return _translations(language)[_STATISTICS + key]


def _frontend_without(copy: Path, gone: str) -> Path:
    """The installed frontend, its English config strings without those
    starting with ``gone``; every other file is the installed one."""
    installed = hass_frontend.where()
    config = Path("static", "translations", "config")
    for depth in range(len(config.parts) + 1):
        here = Path(*config.parts[:depth])
        (copy / here).mkdir(exist_ok=True)
        for entry in (installed / here).iterdir():
            if depth < len(config.parts) and entry.name == config.parts[depth]:
                continue
            if depth == len(config.parts) and re.fullmatch(r"en-\w+\.json", entry.name):
                strings = json.loads(entry.read_text("utf-8"))
                kept = {k: v for k, v in strings.items() if not k.startswith(gone)}
                (copy / here / entry.name).write_text(json.dumps(kept), "utf-8")
            else:
                (copy / here / entry.name).symlink_to(entry)
    return copy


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
    assert "''" not in fix["description"]
    assert fix["title"] == _frontend("en", "fix_issue.units_changed.title")
    assert "(sensor.power)" in fix["text"][0]
    info = _STATISTICS + "fix_issue.units_changed.info_text_"
    assert len(fix["text"]) == len([k for k in _translations("en") if info in k]) > 1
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
    assert clear["label"] == _frontend("en", "fix_issue.units_changed.clear")
    assert "warnings" not in result


async def test_the_text_is_in_the_language_home_assistant_uses(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """The frontend's strings of Home Assistant's language, as its dialog shows."""
    await hass.config.async_update(language="de")
    issue_id = _raise(hass, "units_changed", _UNITS)

    result, _ = await _health(component_core_client)

    fix = _rows(result["repairs"]["issues"])[issue_id]["statistics_issue"]
    assert fix["title"] == _frontend("de", "fix_issue.units_changed.title")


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


async def test_a_sensor_repair_of_another_kind_gets_no_statistics_issue(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """Only the issue types the frontend's statistics dialogs handle get one."""
    ir.async_create_issue(
        hass,
        "sensor",
        "other",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="other",
    )

    result, sent = await _health(component_core_client)

    assert statistics_issues.WS_STATISTICS_ISSUES in sent
    assert "statistics_issue" not in _rows(result["repairs"]["issues"])["other"]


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


async def _overview_repairs(client: HomeAssistantClient) -> dict[str, Any]:
    tools = SearchTools(client, SmartSearchTools(client=client))
    result = await tools.ha_get_overview(fields=["repairs", "warnings"])
    return {"repairs": {"issues": result["repairs"]}, "warnings": result["warnings"]}


async def _health_repairs(client: HomeAssistantClient) -> dict[str, Any]:
    return (await _health(client))[0]


@pytest.mark.parametrize(
    "read", [_health_repairs, _overview_repairs], ids=["system-health", "overview"]
)
async def test_a_frontend_without_the_dialogs_says_so(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    read: Any,
) -> None:
    """Core's repairs are still listed; a warning says what is missing."""
    monkeypatch.setattr(FrontendBuild, "module_containing", lambda self, *m: None)
    issue_id = _raise(hass, "units_changed", _UNITS)

    result = await read(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


async def test_a_dialog_that_sends_nothing_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog the stand-in no longer runs is a warning, not fixes-less text."""
    monkeypatch.setattr(FrontendBuild, "run_expression", lambda self, *a: [])
    issue_id = _raise(hass, "units_changed", _UNITS)

    result = await _health_repairs(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert any("sent no command" in w for w in result["warnings"])


@pytest.mark.parametrize("dropped", ["title", "info_text_"], ids=["title", "text"])
async def test_a_dialog_without_its_title_or_text_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    dropped: str,
) -> None:
    """A frontend that renamed the dialog's strings is a warning, not half a row."""
    gone = f"{_STATISTICS}fix_issue.units_changed.{dropped}"
    frontend = _frontend_without(tmp_path, gone)
    monkeypatch.setattr(hass_frontend, "where", lambda: frontend)
    issue_id = _raise(hass, "units_changed", _UNITS)

    result = await _health_repairs(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


@pytest.mark.parametrize(
    "read", [_health_repairs, _overview_repairs], ids=["system-health", "overview"]
)
async def test_a_frontend_still_indexed_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    read: Any,
) -> None:
    """The component's error is a warning; Core's repairs stand."""
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )
    issue_id = _raise(hass, "units_changed", _UNITS)

    result = await read(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert any("still being indexed" in w for w in result["warnings"])
