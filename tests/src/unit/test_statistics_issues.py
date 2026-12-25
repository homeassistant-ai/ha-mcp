"""Statistics repairs carry the frontend's text and fixes.

Core raises its sensor statistics repairs without a description and not
fixable; the frontend's Repairs page opens its statistics dialog for them. Core's
recorder raises the repairs here, from a stored statistic and the sensor's state,
and the text and fixes come from the installed frontend through the component.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import hass_frontend
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.components.recorder.common import async_wait_recording_done

from custom_components.ha_mcp_tools import card_definitions, statistics_issues
from custom_components.ha_mcp_tools.frontend_build import FrontendBuild
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_logs_manage import LogsManageTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.tools.tools_system import SystemTools

from ._card_definitions_core import fresh_card_state as fresh_card_state
from ._client_spies import sent_commands
from ._component_frames import pooled

# The recorder sets its database up before ``hass`` starts.
pytestmark = pytest.mark.usefixtures("recorder_mock", "fresh_card_state")

POWER, WIND, OLD = "sensor.power", "sensor.wind", "sensor.old"


@pytest.fixture
async def repairs(hass: HomeAssistant) -> None:
    for domain in ("system_health", "repairs", "llm", "config", "sensor"):
        assert await async_setup_component(hass, domain, {})


async def _manage(client: HomeAssistantClient, action: str, data: Any = None) -> None:
    result = await LogsManageTools(client).ha_manage_logs(action=action, data=data)
    assert result["success"] is True


async def _raised(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    statistic_id: str,
    *,
    stored: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Let Core's recorder compare a ``stored`` statistic with the sensor's
    ``state`` and raise what it finds."""
    metadata = {
        "source": "recorder",
        "statistic_id": statistic_id,
        "name": None,
        "has_sum": False,
        "mean_type": 1,
        "unit_class": None,
    }
    start = datetime(2024, 1, 1, tzinfo=UTC).isoformat()
    await _manage(
        client,
        "recorder/import_statistics",
        {"metadata": metadata | stored, "stats": [{"start": start, "mean": 1.0}]},
    )
    hass.states.async_set(statistic_id, "5", state)
    await _refresh(hass, client)


async def _refresh(hass: HomeAssistant, client: HomeAssistantClient) -> None:
    await async_wait_recording_done(hass)
    await _manage(client, "recorder/update_statistics_issues")
    await async_wait_recording_done(hass)


async def _units_changed(hass: HomeAssistant, client: HomeAssistantClient) -> str:
    """A statistic stored in m³ of a sensor that now measures W."""
    await _raised(
        hass,
        client,
        POWER,
        stored={"unit_of_measurement": "m³", "unit_class": "volume"},
        state={
            "friendly_name": "Plug power",
            "unit_of_measurement": "W",
            "device_class": "power",
            "state_class": "measurement",
        },
    )
    return f"units_changed_{POWER}"


_STATISTICS = "ui.panel.config.tools.tabs.statistics."


def _translations(language: str) -> dict[str, str]:
    """The installed frontend's config translations."""
    translations = hass_frontend.where() / "static" / "translations" / "config"
    [path] = translations.glob(f"{language}-[0-9a-f]*.json")
    return json.loads(path.read_text("utf-8"))


def _frontend(language: str, key: str) -> str:
    """The installed frontend's ``ui.panel.config.tools.tabs.statistics.<key>``."""
    return _translations(language)[_STATISTICS + key]


def _rows(issues: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {issue["issue_id"]: issue for issue in issues}


async def _health(client: HomeAssistantClient) -> tuple[dict[str, Any], list[str]]:
    """The repairs section, and the commands it sent over the component socket."""
    with sent_commands(await pooled(client)) as spy:
        result = await SystemTools(client).ha_get_system_health(include=["repairs"])
    return result, [call.args[0] for call in spy.call_args_list]


async def test_a_statistics_repair_carries_the_dialogs_text_and_fixes(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """A unit change has the dialog's strings, as the frontend ships them, with
    the values the dialog passes, and its two choices, each the command the
    dialog sends."""
    issue_id = await _units_changed(hass, component_core_client)

    result, sent = await _health(component_core_client)

    assert sent.count("ha_mcp_tools/statistics_issues") == 1
    row = _rows(result["repairs"]["issues"])[issue_id]
    assert "description" not in row  # Core's answer has none
    shown = row["statistics_issue"]
    assert shown["title"] == {"text": _frontend("en", "fix_issue.units_changed.title")}
    assert shown["text"][0] == {
        "text": _frontend("en", "fix_issue.units_changed.info_text_1"),
        "values": {
            "name": "Plug power",
            "statistic_id": POWER,
            "current_unit": "W",
            "previous_unit": "m³",
        },
    }
    info = _STATISTICS + "fix_issue.units_changed.info_text_"
    assert len(shown["text"]) == len([k for k in _translations("en") if info in k]) > 1
    # The Statistics tab's text comes with Core's own data for the repair.
    issue = ir.async_get(hass).async_get_issue("sensor", issue_id)
    assert issue is not None
    data = issue.data
    assert shown["description"] == {
        "text": _frontend("en", "issues.units_changed"),
        "values": data,
    }
    update, clear = shown["fixes"]
    assert update == {
        "tool": "ha_manage_logs",
        "action": "recorder/update_statistics_metadata",
        "data": {
            "statistic_id": POWER,
            "unit_of_measurement": "W",
            "unit_class": "power",
        },
        "label": {
            "text": _frontend("en", "fix_issue.units_changed.update"),
            "values": data,
        },
    }
    assert clear == {
        "tool": "ha_manage_logs",
        "action": "recorder/clear_statistics",
        "data": {"statistic_ids": [POWER]},
        "label": {"text": _frontend("en", "fix_issue.units_changed.clear")},
    }
    assert not any("tatistic" in w for w in result.get("warnings", []))


@pytest.mark.parametrize("choice", [0, 1], ids=["update", "clear"])
async def test_a_listed_fix_removes_the_repair(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    choice: int,
) -> None:
    """Each fix, handed to the tool it names, solves what Core's recorder found."""
    issue_id = await _units_changed(hass, component_core_client)
    listed = _rows((await _health_repairs(component_core_client))["repairs"]["issues"])
    fix = listed[issue_id]["statistics_issue"]["fixes"][choice]

    await _manage(component_core_client, fix["action"], fix["data"])
    await _refresh(hass, component_core_client)

    after = await _health_repairs(component_core_client)
    assert issue_id not in _rows(after["repairs"]["issues"])


async def test_a_sensor_without_a_unit_passes_none_on(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """The value is the dialog's null, not a text made of it."""
    await _raised(
        hass,
        component_core_client,
        POWER,
        stored={"unit_of_measurement": "m³", "unit_class": "volume"},
        state={"state_class": "measurement"},
    )

    result, _ = await _health(component_core_client)

    [row] = result["repairs"]["issues"]
    assert row["statistics_issue"]["text"][0]["values"]["current_unit"] is None


async def test_the_name_is_the_one_the_frontend_composes(
    hass: HomeAssistant,
    repairs: None,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """The dialog names a registered entity by its device and entity names."""
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "washer")},
        name="Washer",
    )
    entity_registry.async_get_or_create(
        "sensor",
        "test",
        "power",
        suggested_object_id="power",
        device_id=device.id,
        has_entity_name=True,
        original_name="Load",
    )
    issue_id = await _units_changed(hass, component_core_client)

    result, _ = await _health(component_core_client)

    shown = _rows(result["repairs"]["issues"])[issue_id]["statistics_issue"]
    assert shown["text"][0]["values"]["name"] == "Washer Load"


async def test_the_name_includes_the_parent_device(
    hass: HomeAssistant,
    repairs: None,
    area_registry: ar.AreaRegistry,
    device_registry: dr.DeviceRegistry,
    entity_registry: er.EntityRegistry,
    component_core_client: HomeAssistantClient,
) -> None:
    """An entity of a child device, in an area of its own."""
    config_entry = MockConfigEntry(domain="test")
    config_entry.add_to_hass(hass)
    panel = device_registry.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "panel")},
        name="Panel",
    )
    meter = device_registry.async_get_or_create_child(
        config_entry_id=config_entry.entry_id,
        identifiers={("test", "meter")},
        name="Meter",
        parent_device_id=panel.id,
    )
    entity_registry.async_get_or_create(
        "sensor",
        "test",
        "power",
        suggested_object_id="power",
        device_id=meter.id,
        has_entity_name=True,
        original_name="Load",
    )
    entity_registry.async_update_entity(
        POWER, area_id=area_registry.async_create("Garage").id
    )
    issue_id = await _units_changed(hass, component_core_client)

    result, _ = await _health(component_core_client)

    shown = _rows(result["repairs"]["issues"])[issue_id]["statistics_issue"]
    assert shown["text"][0]["values"]["name"] == "Panel Meter Load"


async def test_the_text_is_in_the_language_home_assistant_uses(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """The frontend's strings of Home Assistant's language, as its dialog shows."""
    await hass.config.async_update(language="de")
    issue_id = await _units_changed(hass, component_core_client)

    result, _ = await _health(component_core_client)

    shown = _rows(result["repairs"]["issues"])[issue_id]["statistics_issue"]
    assert shown["title"]["text"] == _frontend("de", "fix_issue.units_changed.title")


async def test_the_shared_dialog_offers_its_one_fix(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """The other types open the shared dialog, whose only fix clears the
    statistic; it names the mean types. The overview's rows carry it too."""
    await _raised(
        hass,
        component_core_client,
        WIND,
        stored={"unit_of_measurement": "°"},
        state={
            "unit_of_measurement": "°",
            "device_class": "wind_direction",
            "state_class": "measurement_angle",
        },
    )
    await _raised(
        hass,
        component_core_client,
        OLD,
        stored={"unit_of_measurement": "W", "unit_class": "power"},
        state={"unit_of_measurement": "W"},
    )

    tools = SearchTools(
        component_core_client, SmartSearchTools(client=component_core_client)
    )
    result = await tools.ha_get_overview(fields=["repairs", "warnings"])

    rows = _rows(result["repairs"])
    mean, removed = f"mean_type_changed_{WIND}", f"state_class_removed_{OLD}"
    for issue_id, statistic_id in ((mean, WIND), (removed, OLD)):
        assert rows[issue_id]["statistics_issue"]["fixes"] == [
            {
                "tool": "ha_manage_logs",
                "action": "recorder/clear_statistics",
                "data": {"statistic_ids": [statistic_id]},
            }
        ]
    values = rows[mean]["statistics_issue"]["text"][0]["values"]
    assert values["metadata_mean_type"] == _frontend("en", "mean_type.1")
    assert values["state_mean_type"] == _frontend("en", "mean_type.2")
    assert "warnings" not in result


async def test_a_sensor_repair_of_another_kind_gets_no_statistics_issue(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    """Only the sensor repairs Core's statistics pattern names get one."""
    foreign = f"units_changed_{POWER}"
    for domain, issue_id in (("sensor", "other"), ("other", foreign)):
        ir.async_create_issue(
            hass,
            domain,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="other",
        )

    result, sent = await _health(component_core_client)

    assert "ha_mcp_tools/statistics_issues" in sent
    rows = _rows(result["repairs"]["issues"])
    assert set(rows) == {"other", foreign}
    assert not any("statistics_issue" in row for row in rows.values())


async def test_without_a_repair_the_component_is_not_asked(
    hass: HomeAssistant, repairs: None, component_core_client: HomeAssistantClient
) -> None:
    result, sent = await _health(component_core_client)

    assert result["repairs"]["issues"] == []
    assert "ha_mcp_tools/statistics_issues" not in sent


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
    monkeypatch.setattr(FrontendBuild, "module_at", lambda self, source: None)
    issue_id = await _units_changed(hass, component_core_client)

    result = await read(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


@pytest.mark.parametrize(
    ("method", "changed"),
    [
        ("module_body", lambda body: body.replace("render(){", "draw(){")),
        (
            "module_body",
            lambda body: body.replace("async _fixIssue(){", "async _fix(){"),
        ),
        ("export_definitions", lambda definitions: {}),
    ],
    ids=["render", "fix", "entity-name"],
)
async def test_a_dialog_with_another_layout_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    changed: Any,
) -> None:
    """A frontend that renamed what the read looks for is a warning, no error."""
    installed = getattr(FrontendBuild, method)
    monkeypatch.setattr(
        FrontendBuild, method, lambda self, module: changed(installed(self, module))
    )
    issue_id = await _units_changed(hass, component_core_client)

    result = await _health_repairs(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


async def test_a_dialog_that_sends_nothing_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog the stand-in no longer runs is a warning, not fixes-less text."""
    installed = FrontendBuild.run_expression
    monkeypatch.setattr(
        FrontendBuild,
        "run_expression",
        lambda self, module, expr, *args: (
            [] if "callWS" in expr else installed(self, module, expr, *args)
        ),
    )
    issue_id = await _units_changed(hass, component_core_client)

    result = await _health_repairs(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


@pytest.mark.parametrize("dropped", ["title", "info_text_"], ids=["title", "text"])
async def test_a_dialog_without_its_title_or_text_leaves_the_repairs(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    dropped: str,
) -> None:
    """A frontend that renamed the dialog's strings is a warning, not half a row."""
    gone = f"{_STATISTICS}fix_issue.units_changed.{dropped}"
    installed = statistics_issues.statistics_strings
    monkeypatch.setattr(
        statistics_issues,
        "statistics_strings",
        lambda root, language: {
            key: value
            for key, value in installed(root, language).items()
            if not key.startswith(gone)
        },
    )
    issue_id = await _units_changed(hass, component_core_client)

    result = await _health_repairs(component_core_client)

    assert "statistics_issue" not in _rows(result["repairs"]["issues"])[issue_id]
    assert statistics_issues.NOT_FOUND in " ".join(result["warnings"])


@pytest.mark.parametrize(
    "read", [_health_repairs, _overview_repairs], ids=["system-health", "overview"]
)
async def test_a_failed_statistics_command_is_the_tools_error(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    read: Any,
) -> None:
    """A component that fails is not answered as success without the texts."""
    await _units_changed(hass, component_core_client)
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )

    with pytest.raises(ToolError, match="still being indexed"):
        await read(component_core_client)


async def test_a_dismissed_repair_does_not_need_the_frontend(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the listed repairs are read: a dismissed one cannot fail the read."""
    dismissed = await _units_changed(hass, component_core_client)
    ir.async_ignore_issue(hass, "sensor", dismissed, True)
    ir.async_create_issue(
        hass,
        "sensor",
        "other",
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="other",
    )
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )

    result = await _health_repairs(component_core_client)

    assert list(_rows(result["repairs"]["issues"])) == ["other"]


async def test_a_fix_that_throws_is_the_tools_error(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dialog's fix that no longer runs is not answered as fewer fixes."""
    installed = FrontendBuild.module_body
    head = "async _fixIssue(){"
    monkeypatch.setattr(
        FrontendBuild,
        "module_body",
        lambda self, module: installed(self, module).replace(
            head, head + "this.hass.config.components;"
        ),
    )
    await _units_changed(hass, component_core_client)

    with pytest.raises(ToolError, match="text and fixes for statistics repairs"):
        await _health(component_core_client)


@pytest.mark.legacy_component_fallback
async def test_the_fallback_setting_keeps_the_repairs_of_a_failed_command(
    hass: HomeAssistant,
    repairs: None,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    issue_id = await _units_changed(hass, component_core_client)
    monkeypatch.setattr(
        card_definitions, "async_get_definitions", AsyncMock(return_value=None)
    )

    result = await _health_repairs(component_core_client)

    assert issue_id in _rows(result["repairs"]["issues"])
    assert "still being indexed" in " ".join(result["warnings"])
