"""A helper's options go back as Home Assistant stored them, not through a form.

A form need not take what the integration stores, so a restore that answers one
with the stored options fails, or drops some of them without a word. Core's own
``tod`` and ``utility_meter`` run here, and Core migrates the older options.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
import yaml
from homeassistant.components.recorder import Recorder
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigSubentryData,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp import backup_manager as bm
from ha_mcp.client.rest_client import HomeAssistantClient

from .._backup_core import backup_settings as backup_settings
from .._backup_core import forget_stored_version, set_stored_version
from .._backup_core import snapshot_manager as snapshot_manager
from .._command_faults import unanswered
from .._component_core import ws_result
from ._utility_meter_core import meter_options, set_up_meter


@pytest.fixture
async def manager(
    snapshot_manager: bm.BackupManager,
    component_core_client: HomeAssistantClient,
) -> bm.BackupManager:
    """Its component answers the ``stored_*`` commands."""
    return snapshot_manager


async def _captured(
    manager: bm.BackupManager, entry: ConfigEntry, domain: str | None = None
) -> Path:
    domain = domain or f"helper_{entry.domain}"
    path = await manager.maybe_snapshot(domain, entry.entry_id, force=True)
    assert path is not None
    return path


# What Core's own creation forms take, and how 2026.12 stored the answers.
_ANSWERS: dict[str, dict[str, Any]] = {
    "template": {
        "name": "Example",
        "state": "{{ 1 }}",
        "additional_options": {"availability": "{{ true }}"},
    },
    "tod": {"name": "Morning", "after_time": "06:00:00", "before_time": "09:00:00"},
}
_EDITS = {"template": {"state": "{{ 2 }}"}, "tod": {"after_time": "07:00:00"}}


async def _created(hass: HomeAssistant, domain: str) -> ConfigEntry:
    """A helper made through Core's own creation form."""
    flows = hass.config_entries.flow
    step = await flows.async_init(domain, context={"source": "user"})
    if step["type"] is FlowResultType.MENU:
        step = await flows.async_configure(step["flow_id"], {"next_step_id": "sensor"})
    step = await flows.async_configure(step["flow_id"], _ANSWERS[domain])
    assert step["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry: ConfigEntry = step["result"]
    return entry


async def _edited(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """The helper changed through Core's options form."""
    before = dict(entry.options)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    answers = {k: v for k, v in _ANSWERS[entry.domain].items() if k != "name"}
    answers |= _EDITS[entry.domain]
    assert form["data_schema"] is not None
    if "after_sun" in form["data_schema"].schema:  # since 2027.1
        del answers["after_time"]
        answers |= {"after": "sun", "after_sun": "sunset"}
    await hass.config_entries.options.async_configure(form["flow_id"], answers)
    await hass.async_block_till_done()
    assert entry.options != before


@pytest.mark.parametrize("domain", sorted(_ANSWERS))
@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
@pytest.mark.parametrize("before_upgrade", [False, True], ids=["now", "before_upgrade"])
async def test_a_helper_whose_form_does_not_take_its_stored_options_is_restored(
    hass: HomeAssistant,
    manager: bm.BackupManager,
    domain: str,
    deleted: bool,
    before_upgrade: bool,
) -> None:
    """2027.1 stores what these forms take in another layout. A backup from
    before the upgrade holds the old one and no version: its form still takes
    it, and Core storing it in the new layout is no mismatch."""
    entry = await _created(hass, domain)
    saved = dict(entry.options)
    path = await _captured(manager, entry)
    if before_upgrade:
        data = yaml.safe_load(path.read_text())
        kind = {
            k: v for k, v in data["config"]["options"].items() if k == "template_type"
        }
        data["config"]["options"] = {**_ANSWERS[domain], **kind}
        path.write_text(yaml.safe_dump(data))
        forget_stored_version(path)
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        await _edited(hass, entry)

    result = await manager.restore_snapshot(path.name)

    (restored,) = hass.config_entries.async_entries(domain)
    assert restored.options == saved
    assert restored.state is ConfigEntryState.LOADED
    assert result["verification_status"] == "matched"


@pytest.mark.parametrize(
    ("domain", "deleted"),
    [
        ("helper_history_stats", False),
        ("helper_history_stats", True),
        # What enabling or disabling the entry takes; it recreates nothing.
        ("integration", False),
    ],
)
async def test_a_backup_without_the_option_that_shows_its_others_is_restored(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    manager: bm.BackupManager,
    domain: str,
    deleted: bool,
) -> None:
    """Since 2027.1 history_stats counts today, and drops the start and end,
    without ``period: custom``, which an older backup does not have."""
    hass.states.async_set("binary_sensor.door", "on")
    window = {"start": "{{ today_at() }}", "end": "{{ now() }}"}
    flows = hass.config_entries.flow
    step = await flows.async_init("history_stats", context={"source": "user"})
    asked = {"name": "Open", "entity_id": "binary_sensor.door", "type": "time"}
    step = await flows.async_configure(step["flow_id"], asked)
    step = await flows.async_configure(step["flow_id"], {"state": ["on"]})
    assert step["data_schema"] is not None
    since_2027_1 = "period" in step["data_schema"].schema
    period = {"period": "custom"} if since_2027_1 else {}
    step = await flows.async_configure(step["flow_id"], {**window, **period})
    entry: ConfigEntry = step["result"]
    await hass.async_block_till_done()
    saved = dict(entry.options)
    path = await _captured(manager, entry, domain)
    data = yaml.safe_load(path.read_text())
    data["config"]["options"].pop("period", None)
    path.write_text(yaml.safe_dump(data))
    forget_stored_version(path)
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        changed = {**saved, "end": "{{ now() - timedelta(hours=1) }}"}
        if since_2027_1:
            changed = {k: v for k, v in saved.items() if k not in window}
            changed["period"] = "today"
        hass.config_entries.async_update_entry(entry, options=changed)
    await hass.async_block_till_done()

    result = await manager.restore_snapshot(path.name)

    (restored,) = hass.config_entries.async_entries("history_stats")
    assert restored.options == saved
    # An integration's restore raises when it could not confirm the options.
    assert result.get("verification_status", "matched") == "matched"


async def test_an_option_fixed_at_creation_goes_back(
    hass: HomeAssistant, manager: bm.BackupManager
) -> None:
    """No options form of a meter offers its cycle."""
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "cycle": "monthly"}
    )
    await hass.async_block_till_done()

    await manager.restore_snapshot(path.name)

    assert entry.options == meter_options()


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
async def test_options_of_an_older_release_are_migrated_by_core(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    manager: bm.BackupManager,
    deleted: bool,
) -> None:
    """Core once allowed an offset of 28 days and clamps it to 27 on upgrade."""
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    set_stored_version(path, 2, offset=28)
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)

    result = await manager.restore_snapshot(path.name)

    (restored,) = hass.config_entries.async_entries("utility_meter")
    assert restored.options == {**meter_options(), "offset": 27}
    assert restored.minor_version == entry.minor_version
    assert restored.state is ConfigEntryState.LOADED
    assert result["verification_status"] == "matched"
    assert entity_registry.async_get("sensor.energy") is not None


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
async def test_options_core_cannot_migrate_leave_nothing_changed(
    hass: HomeAssistant, manager: bm.BackupManager, deleted: bool
) -> None:
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    set_stored_version(path, 2, offset=28)
    before = [entry.as_dict()["options"]]
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
        before = []

    with (
        patch(
            "homeassistant.components.utility_meter.async_migrate_entry",
            AsyncMock(return_value=False),
        ),
        pytest.raises(bm.BackupRestoreError) as refused,
    ):
        await manager.restore_snapshot(path.name)

    assert refused.value.outcome["reason"] == "migration_failed"
    assert refused.value.outcome["apply_status"] == "not_applied"
    entries = hass.config_entries.async_entries("utility_meter")
    assert [dict(e.options) for e in entries] == before


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
async def test_a_restore_without_an_answer_is_unknown_and_not_tried_again(
    hass: HomeAssistant,
    manager: bm.BackupManager,
    monkeypatch: pytest.MonkeyPatch,
    deleted: bool,
) -> None:
    """Core may still apply it: a second try through the forms could add a
    second helper."""
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    command = "stored_options_restore"
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
        command = "stored_entry_recreate"
    else:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "cycle": "monthly"}
        )
    await hass.async_block_till_done()

    async with unanswered(hass, f"ha_mcp_tools/{command}", monkeypatch):
        with pytest.raises(bm.BackupRestoreError) as unknown:
            await manager.restore_snapshot(path.name)
    await hass.async_block_till_done()

    assert unknown.value.outcome["apply_status"] == "unknown"
    # The one Core was given, once it got to it.
    (applied,) = hass.config_entries.async_entries("utility_meter")
    assert applied.options == meter_options()


async def test_options_of_a_newer_release_go_through_the_form(
    hass: HomeAssistant,
    manager: bm.BackupManager,
    component_core_client: HomeAssistantClient,
) -> None:
    """Core never migrates down, so after a downgrade its form judges them."""
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    set_stored_version(path, entry.minor_version + 1)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "source": "sensor.other"}
    )
    await hass.async_block_till_done()

    with patch.object(
        component_core_client,
        "submit_options_flow_step",
        wraps=component_core_client.submit_options_flow_step,
    ) as submitted:
        await manager.restore_snapshot(path.name)

    submitted.assert_awaited_once()
    assert entry.options == meter_options()


async def test_ha_mcp_own_entries_are_never_written(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """They run the server that asks, and hold its access settings."""
    own = MockConfigEntry(
        domain="ha_mcp_tools",
        options={"kept": 1},
        subentries_data=[
            ConfigSubentryData(
                data={"kept": 1}, subentry_type="t", title="Kept", unique_id=None
            )
        ],
    )
    own.add_to_hass(hass)
    before = own.as_dict()
    (subentry,) = own.subentries.values()
    target, version = {"entry_id": own.entry_id}, {"version": 1, "minor_version": 1}

    replies = [
        await ws_result(component_ws, f"ha_mcp_tools/{command}", **fields, **version)
        for command, fields in (
            ("stored_options_restore", {**target, "options": {}}),
            (
                "stored_entry_recreate",
                {"domain": own.domain, "title": own.title, "options": {}},
            ),
            ("stored_subentry_restore", {**target, **subentry.as_dict(), "data": {}}),
        )
    ]

    assert replies == [{"applied": False, "refused": "own_entry"}] * 3
    assert hass.config_entries.async_entries("ha_mcp_tools") == [own]
    assert own.as_dict() == before
