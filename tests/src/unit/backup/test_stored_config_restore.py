"""A helper's options go back as Home Assistant stored them, not through a form.

A form need not take what the integration stores, so a restore that answers one
with the stored options fails, or drops some of them without a word. Core's own
helpers run here, and Core migrates the older options.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import probatio
import pytest
import yaml
from homeassistant.components.recorder import Recorder
from homeassistant.components.utility_meter import async_setup_entry as set_up_entry
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlow,
    ConfigSubentry,
    ConfigSubentryData,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
)

from custom_components.ha_mcp_tools import flow_step
from ha_mcp import backup_manager as bm
from ha_mcp.backup_engine.errors import BackupRestoreError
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
    # Always so once 2027.1 is released.
    if "after_sun" in form["data_schema"].schema:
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
    # Always so once 2027.1 is released.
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

    def held() -> list[tuple[dict[str, Any], int, int]]:
        entries = hass.config_entries.async_entries("utility_meter")
        return [(dict(e.options), e.version, e.minor_version) for e in entries]

    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
    before = held()

    with (
        patch(
            "homeassistant.components.utility_meter.async_migrate_entry",
            AsyncMock(return_value=False),
        ),
        pytest.raises(BackupRestoreError) as refused,
    ):
        await manager.restore_snapshot(path.name)

    assert refused.value.outcome["reason"] == "migration_failed"
    assert refused.value.outcome["apply_status"] == "not_applied"
    assert held() == before


async def test_a_disabled_helper_migrates_its_older_options_when_it_is_enabled(
    hass: HomeAssistant, manager: bm.BackupManager
) -> None:
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    set_stored_version(path, 2, offset=28)
    entries = hass.config_entries
    await entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)

    result = await manager.restore_snapshot(path.name)

    assert (entry.minor_version, entry.options["offset"]) == (2, 28)
    assert "warnings" not in result["result"]
    await entries.async_set_disabled_by(entry.entry_id, None)
    assert entry.options["offset"] == 27
    assert entry.state is ConfigEntryState.LOADED


@pytest.mark.parametrize("deleted", [False, True], ids=["changed", "deleted"])
@pytest.mark.parametrize("older", [False, True], ids=["now", "older"])
async def test_a_restored_helper_that_does_not_run_is_named(
    hass: HomeAssistant, manager: bm.BackupManager, deleted: bool, older: bool
) -> None:
    """Its options are back, but Core cannot set it up with them: the sensor it
    measures was deleted since."""
    entry = await set_up_meter(hass)
    path = await _captured(manager, entry)
    set_stored_version(path, 2 if older else entry.minor_version, source="0" * 32)
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
        with pytest.raises(BackupRestoreError, match="in state setup_error"):
            await manager.restore_snapshot(path.name)
        return

    result = await manager.restore_snapshot(path.name)

    assert entry.options["source"] == "0" * 32
    assert result["verification_status"] == "matched"
    (warning,) = result["result"]["warnings"]
    assert "in state setup_error" in warning


async def test_a_restore_does_not_wait_for_a_slow_setup(
    hass: HomeAssistant, manager: bm.BackupManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server gives up on the command after a while and would report a
    restore Core applied as failed. One made meanwhile is set up afterwards."""
    entry = await set_up_meter(hass)
    first = await _captured(manager, entry)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "net_consumption": True}
    )
    await hass.async_block_till_done()
    second = await _captured(manager, entry)
    ready = asyncio.Event()
    ran_with: list[bool] = []

    async def slow(hass: HomeAssistant, entry: ConfigEntry) -> None:
        ran_with.append(entry.options["net_consumption"])
        await ready.wait()
        await set_up_entry(hass, entry)

    monkeypatch.setattr(flow_step, "RELOAD_WAIT_S", 0.05)
    with patch("homeassistant.components.utility_meter.async_setup_entry", slow):
        results = [await manager.restore_snapshot(p.name) for p in (first, second)]
        ready.set()
        await hass.async_block_till_done()

    for result in results:
        assert result["verification_status"] == "matched"
        (warning,) = result["result"]["warnings"]
        assert "had not finished" in warning
    assert ran_with == [False, True]
    assert entry.state is ConfigEntryState.LOADED


_WRAPPED: dict[str, tuple[dict[str, Any], str]] = {
    "group": (
        {"name": "All", "entities": ["switch.lamp"], "hide_members": True, "all": True},
        "switch",
    ),
    "switch_as_x": (
        {"entity_id": "switch.lamp", "invert": False, "target_domain": "light"},
        "",
    ),
}


@pytest.mark.parametrize(
    ("domain", "deleted"),
    [("group", False), ("group", True), ("switch_as_x", True)],
)
async def test_a_restored_helper_hides_what_it_stands_for_again(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    manager: bm.BackupManager,
    domain: str,
    deleted: bool,
) -> None:
    """Core's own flows hide it beside storing the options, and it is shown
    again when the helper goes or no longer asks for it."""
    lamp = entity_registry.async_get_or_create(
        "switch", "probe", "1", suggested_object_id="lamp"
    ).entity_id
    answers, menu = _WRAPPED[domain]
    flows = hass.config_entries.flow
    step = await flows.async_init(domain, context={"source": "user"})
    if menu:
        step = await flows.async_configure(step["flow_id"], {"next_step_id": menu})
    step = await flows.async_configure(step["flow_id"], answers)
    entry: ConfigEntry = step["result"]
    await hass.async_block_till_done()

    def hidden() -> bool:
        row = entity_registry.async_get(lamp)
        assert row is not None
        return row.hidden

    assert hidden()
    path = await _captured(manager, entry)
    if deleted:
        await hass.config_entries.async_remove(entry.entry_id)
    else:
        form = await hass.config_entries.options.async_init(entry.entry_id)
        shown = {k: v for k, v in answers.items() if k != "name"}
        await hass.config_entries.options.async_configure(
            form["flow_id"], {**shown, "hide_members": False}
        )
    await hass.async_block_till_done()
    assert not hidden()

    await manager.restore_snapshot(path.name)

    assert hidden()


_ROOMS = "restored_rooms"


class _RoomFlow(ConfigSubentryFlow):
    """The room is the subentry's unique id and its sensor's, as Tomorrow.io
    keys a location and its entities by the coordinates. A subentry without data
    keeps it nowhere else, as SMTP does a recipient. Any other data stays, as
    with a Fish Audio voice."""

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        step = "opened" if user_input is None else "answered"
        if self._get_entry().data.get("refuses_when") == step:
            return self.async_abort(reason="room_locked")
        if user_input is None:
            shown = {"suggested_value": subentry.unique_id}
            schema = probatio.Schema(
                {probatio.Required("room", description=shown): str}
            )
            return self.async_show_form(step_id="reconfigure", data_schema=schema)
        registry, room = er.async_get(self.hass), user_input["room"]
        assert subentry.unique_id is not None
        sensor = registry.async_get_entity_id("sensor", _ROOMS, subentry.unique_id)
        assert sensor is not None
        if room != subentry.unique_id:
            registry.async_update_entity(sensor, new_unique_id=room)
        data = {**subentry.data, **user_input} if subentry.data else {}
        return self.async_update_and_abort(
            self._get_entry(), subentry, data=data, unique_id=room
        )


class _RoomsFlow(ConfigFlow):
    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        return {"room": _RoomFlow}


@pytest.fixture
async def attic(
    hass: HomeAssistant, entity_registry: er.EntityRegistry
) -> AsyncIterator[MockConfigEntry]:
    """An entry with the room ``attic`` and its ``sensor.room``; it does not
    start with ``no_light`` in its data."""

    async def set_up(hass: HomeAssistant, entry: ConfigEntry) -> None:
        if entry.data.get("no_light"):
            raise ConfigEntryError("it is dark")

    mock_integration(hass, MockModule(_ROOMS, async_setup_entry=set_up))
    mock_platform(hass, f"{_ROOMS}.config_flow")
    room = ConfigSubentryData(
        data={"room": "attic"}, subentry_type="room", title="Room", unique_id="attic"
    )
    entry = MockConfigEntry(domain=_ROOMS, subentries_data=[room])
    entry.add_to_hass(hass)
    entity_registry.async_get_or_create(
        "sensor", _ROOMS, "attic", suggested_object_id="room", config_entry=entry
    )
    with mock_config_flow(_ROOMS, _RoomsFlow):
        yield entry


@pytest.mark.parametrize("starts", [True, False])
async def test_a_reconfigured_subentry_gets_its_unique_id_and_entities_back(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    manager: bm.BackupManager,
    attic: MockConfigEntry,
    starts: bool,
) -> None:
    """With the later id left in place, that room could not be added again, and
    the sensor would come back as a second one. A setting made since, which the
    flow keeps, goes too, and an entry that does not start is named."""
    hass.config_entries.async_update_entry(attic, data={"no_light": not starts})
    ((key, room),) = attic.subentries.items()
    target = f"{attic.entry_id}/{key}"
    path = await manager.maybe_snapshot("helper_config_subentry", target, force=True)
    assert path is not None
    entity_registry.async_update_entity("sensor.room", new_unique_id="cellar")
    hass.config_entries.async_update_subentry(
        attic, room, data={"room": "cellar", "lamp": "on"}, unique_id="cellar"
    )

    result = await manager.restore_snapshot(path.name)

    restored = attic.subentries[key]
    assert (restored.data, restored.unique_id) == ({"room": "attic"}, "attic")
    sensor = entity_registry.async_get("sensor.room")
    assert sensor is not None
    assert sensor.unique_id == "attic"
    assert result["verification_status"] == "matched"
    warnings = result["result"].get("warnings", [])
    assert ["in state setup_error: it is dark" in w for w in warnings] == (
        [] if starts else [True]
    )


@pytest.mark.parametrize(
    ("refuses_when", "saved", "later", "ended"),
    [
        ("opened", {"room": "attic"}, {"room": "cellar"}, "room_locked"),
        ("answered", {"room": "attic"}, {"room": "cellar"}, "room_locked"),
        ("answered", {"room": "attic"}, {"room": "attic"}, "room_locked"),
        # The form shows the later room, and no data tells it the earlier one.
        (None, {}, {}, "reconfigure_successful"),
    ],
    ids=["opened", "answered", "same_data", "only_in_the_unique_id"],
)
async def test_a_subentry_whose_entities_cannot_move_back_is_not_restored(
    hass: HomeAssistant,
    entity_registry: er.EntityRegistry,
    manager: bm.BackupManager,
    attic: MockConfigEntry,
    refuses_when: str | None,
    saved: dict[str, Any],
    later: dict[str, Any],
    ended: str,
) -> None:
    """Core refuses a disabled entry's flow since 2027.1. With only the stored
    data put back, the sensor would be left behind and a second one added."""
    ((key, room),) = attic.subentries.items()
    hass.config_entries.async_update_subentry(attic, room, data=saved)
    target = f"{attic.entry_id}/{key}"
    path = await manager.maybe_snapshot("helper_config_subentry", target, force=True)
    assert path is not None
    entity_registry.async_update_entity("sensor.room", new_unique_id="cellar")
    hass.config_entries.async_update_subentry(
        attic, attic.subentries[key], data=later, unique_id="cellar"
    )
    hass.config_entries.async_update_entry(attic, data={"refuses_when": refuses_when})

    with pytest.raises(BackupRestoreError) as refused:
        await manager.restore_snapshot(path.name)

    assert refused.value.outcome["flow_end"]["reason"] == ended
    assert refused.value.outcome["apply_status"] != "applied"
    kept = attic.subentries[key]
    assert (kept.data, kept.unique_id) == (later, "cellar")
    sensor = entity_registry.async_get("sensor.room")
    assert sensor is not None
    assert sensor.unique_id == "cellar"


async def test_a_deleted_subentry_added_again_by_hand_is_refused_with_the_reason(
    hass: HomeAssistant, manager: bm.BackupManager, attic: MockConfigEntry
) -> None:
    """Core refuses a second one before it writes anything."""
    ((key, room),) = attic.subentries.items()
    target = f"{attic.entry_id}/{key}"
    path = await manager.maybe_snapshot("helper_config_subentry", target, force=True)
    assert path is not None
    by_hand = ConfigSubentry(
        data=room.data, subentry_type="room", title="Mine", unique_id=room.unique_id
    )
    hass.config_entries.async_remove_subentry(attic, key)
    hass.config_entries.async_add_subentry(attic, by_hand)

    with pytest.raises(BackupRestoreError, match="already_configured") as refused:
        await manager.restore_snapshot(path.name)

    assert refused.value.outcome["apply_status"] == "not_applied"
    assert list(attic.subentries.values()) == [by_hand]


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
        with pytest.raises(BackupRestoreError) as unknown:
            await manager.restore_snapshot(path.name)
    await hass.async_block_till_done()

    assert unknown.value.outcome["apply_status"] == "unknown"
    # The one Core was given, once it got to it.
    (applied,) = hass.config_entries.async_entries("utility_meter")
    assert applied.options == meter_options()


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
