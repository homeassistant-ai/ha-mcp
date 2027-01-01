"""Entity backups restored through the component's in-process write.

Core answers the component's ``ha_mcp_tools/entity_entry`` and
``entity_restore`` commands; these tests cover what only that path does and how
the server reads the component's answers. The tests both paths share are in
``test_entity_backup.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.json import json_dumps

from ha_mcp import backup_manager as bm
from ha_mcp.backup_engine.errors import BackupRestoreError
from ha_mcp.backup_engine.handlers import DomainHandler
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
)

from .._backup_core import backup_settings as backup_settings
from .._command_faults import before_handling, unanswered
from ._entity_backup_core import (
    NOT_RESTORED,
    Desk,
    before_command,
    crashing_on,
    entity_snapshot,
    with_config_entry,
    with_device,
    write_count,
    written,
)
from ._entity_backup_core import desk as desk
from ._entity_backup_core import entity_client as entity_client
from ._entity_backup_core import entity_handler as entity_handler
from ._entity_backup_core import entity_manager as entity_manager
from ._entity_backup_core import entity_path as entity_path

RESTORE = "ha_mcp_tools/entity_restore"
CORE_UPDATE = "config/entity_registry/update"

pytestmark = pytest.mark.parametrize("entity_path", ["component"])


@pytest.mark.parametrize(
    "saved",
    [
        er.RegistryEntryHider.INTEGRATION,
        er.RegistryEntryDisabler.HASS,
        er.RegistryEntryDisabler.INTEGRATION,
        er.RegistryEntryDisabler.USER,
    ],
)
async def test_the_component_restores_explicit_hiders_and_disablers(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
    saved: er.RegistryEntryHider | er.RegistryEntryDisabler,
) -> None:
    """Explicit values survive a change of hider or disabler without a Core update."""
    original = entity_registry.async_update_entity(
        desk.entity_id,
        hidden_by=saved if isinstance(saved, er.RegistryEntryHider) else None,
        disabled_by=saved if isinstance(saved, er.RegistryEntryDisabler) else None,
    )
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_update_entity(
        desk.entity_id,
        hidden_by=None,
        disabled_by=er.RegistryEntryDisabler.USER
        if original.disabled_by
        and original.disabled_by is not er.RegistryEntryDisabler.USER
        else None,
    )

    with written(hass) as seen:
        result = await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    entry = entity_registry.async_get(desk.entity_id)
    assert entry is not None
    assert entry.hidden_by is original.hidden_by
    assert entry.disabled_by is original.disabled_by
    assert result["warnings"] == [NOT_RESTORED]
    assert not seen[CORE_UPDATE]


async def test_component_backup_round_trips_every_editable_field(
    hass: HomeAssistant,
    entity_manager: bm.BackupManager,
    entity_registry: er.EntityRegistry,
    desk: Desk,
    no_component_paths: list[str],
) -> None:
    """A saved file restores the whole registry row without either frozen route."""
    original = entity_registry.async_update_entity(
        desk.entity_id,
        name="Task light",
        icon="mdi:lamp",
        device_class="outlet",
        aliases=[er.COMPUTED_NAME, "Desk light"],
        hidden_by=er.RegistryEntryHider.INTEGRATION,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    path = await entity_snapshot(entity_manager, desk.entity_id)
    saved = entity_manager.read_snapshot(path.name)["config"]
    row = json.loads(json_dumps(original.extended_dict))
    _, schema = hass.data["websocket_api"][CORE_UPDATE]
    for key in schema.schema:
        if str(key) in row:
            assert saved[str(key)] == row[str(key)]
    entity_registry.async_update_entity_options(desk.entity_id, "light", None)
    entity_registry.async_update_entity(
        desk.entity_id,
        new_entity_id="light.lamp",
        name=None,
        icon=None,
        device_class=None,
        area_id=None,
        aliases=[],
        labels=set(),
        categories={},
        hidden_by=None,
        disabled_by=None,
    )

    await entity_manager.restore_snapshot(path.name)

    restored = entity_registry.async_get(desk.entry_id)
    assert restored is not None
    assert restored.extended_dict == {
        **original.extended_dict,
        "modified_at": restored.modified_at.timestamp(),
    }
    assert not no_component_paths


@pytest.mark.parametrize("device_enabled", [True, False])
async def test_saved_device_disabler_preserves_cores_enable_answer(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    desk: Desk,
    device_enabled: bool,
) -> None:
    """Core derives the disabler again and reports any required restart or reload."""
    device = with_device(hass, entity_registry, device_registry, desk.entity_id)
    device_registry.async_update_device(
        device.id, disabled_by=dr.DeviceEntryDisabler.USER
    )
    await hass.async_block_till_done()
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    assert snapshot["disabled_by"] == "device"
    if device_enabled:
        device_registry.async_update_device(device.id, disabled_by=None)
        await hass.async_block_till_done()
    entity_registry.async_update_entity(
        desk.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )

    result = await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    entry = entity_registry.async_get(desk.entry_id)
    assert entry is not None
    if device_enabled:
        assert entry.disabled_by is None
        assert result.get("require_restart") or result.get("reload_delay")
    else:
        assert entry.disabled_by is er.RegistryEntryDisabler.DEVICE
    # The entry matches the backup either way: no mismatch is reported.
    assert not any("instead of" in w for w in result.get("warnings", [])), result


async def test_a_disable_after_the_read_is_still_undone_for_a_saved_device_disabler(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    device_registry: dr.DeviceRegistry,
    desk: Desk,
) -> None:
    """The entity is disabled between the restore's read and its write. Core
    derives the saved device disabler from the enabled device, so the entity
    ends enabled, with Core's enable answer."""
    device = with_device(hass, entity_registry, device_registry, desk.entity_id)
    device_registry.async_update_device(
        device.id, disabled_by=dr.DeviceEntryDisabler.USER
    )
    await hass.async_block_till_done()
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    device_registry.async_update_device(device.id, disabled_by=None)
    await hass.async_block_till_done()

    def disable(msg: dict) -> None:
        entity_registry.async_update_entity(
            desk.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

    with before_handling(hass, "ha_mcp_tools/entity_restore", disable):
        result = await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    entry = entity_registry.async_get(desk.entry_id)
    assert entry is not None
    assert entry.disabled_by is None
    assert result.get("require_restart") or result.get("reload_delay")


async def test_the_component_enables_through_cores_update(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """The component write leaves out ``disabled_by`` None; Core's update, with
    its device check and restart answer, enables the entity."""
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_update_entity(
        desk.entity_id, disabled_by=er.RegistryEntryDisabler.USER, name="Desk"
    )

    with written(hass) as seen:
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert await entity_handler.fetch(entity_client, desk.entity_id) == snapshot
    [enable] = seen[CORE_UPDATE]
    assert enable["disabled_by"] is None


async def test_what_core_keeps_of_a_removed_entity_with_a_config_entry(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    with_config_entry(hass, entity_registry, desk.entity_id)
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_remove(desk.entity_id)

    with written(hass) as seen, pytest.raises(BackupRestoreError) as err:
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "entry_deleted"
    assert err.value.outcome["suggestions"][0].startswith(
        "Home Assistant keeps the registry settings of light.desk "
        "while its config entry exists"
    )
    assert write_count(seen) == 0


async def test_what_core_keeps_of_a_removed_entity_without_one(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """Core purges the settings 30 days after the entity was removed."""
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_remove(desk.entity_id)
    [deleted] = entity_registry.deleted_entities.values()
    assert deleted.orphaned_timestamp is not None
    until = datetime.fromtimestamp(deleted.orphaned_timestamp, UTC) + timedelta(days=30)

    with pytest.raises(BackupRestoreError) as err:
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "entry_deleted"
    assert err.value.outcome["suggestions"][0].startswith(
        f"Home Assistant keeps the registry settings of light.desk until "
        f"{until.isoformat()}"
    )


async def test_a_purged_entity_is_said_to_have_no_settings_kept(
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_remove(desk.entity_id)
    with freeze_time(datetime.now(UTC) + timedelta(days=31)):
        entity_registry.async_purge_expired_orphaned_entities()
    assert not entity_registry.deleted_entities

    with pytest.raises(BackupRestoreError) as err:
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "entry_deleted"
    assert err.value.outcome["suggestions"][0].startswith(
        "Home Assistant no longer keeps this entity's registry settings"
    )


async def test_an_entry_removed_before_the_component_write_is_reported(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_update_entity(desk.entity_id, name="Desk")

    with (
        before_command(
            hass, RESTORE, lambda: entity_registry.async_remove(desk.entity_id)
        ),
        pytest.raises(BackupRestoreError) as err,
    ):
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "entry_deleted"
    assert err.value.outcome["suggestions"][0].startswith(
        "Home Assistant keeps the registry settings of light.desk until "
    )


async def test_an_entry_renamed_before_the_component_write_is_not_written(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """The component checks the entity_id it was told against the entry's."""
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_update_entity(desk.entity_id, name="Desk")

    def rename() -> None:
        entity_registry.async_update_entity(desk.entity_id, new_entity_id="light.lamp")

    with (
        before_command(hass, RESTORE, rename),
        pytest.raises(BackupRestoreError) as err,
    ):
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "entity_identity_mismatch"
    assert err.value.outcome["apply_status"] == "not_applied"
    entry = entity_registry.async_get(desk.entry_id)
    assert entry is not None
    assert (entry.entity_id, entry.name) == ("light.lamp", "Desk")


async def test_a_core_refusal_in_the_component_writes_nothing(
    hass: HomeAssistant,
    entity_client: HomeAssistantClient,
    entity_handler: DomainHandler,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """An entity_id taken after the check makes Core refuse the one update
    that carries the rename and every other setting."""
    snapshot = await entity_handler.fetch(entity_client, desk.entity_id)
    entity_registry.async_update_entity(
        desk.entity_id, new_entity_id="light.lamp", name="Desk"
    )

    def take_the_old_id() -> None:
        entity_registry.async_get_or_create(
            "light", "hue", "other", suggested_object_id="desk"
        )

    with (
        before_command(hass, RESTORE, take_the_old_id),
        pytest.raises(BackupRestoreError) as err,
    ):
        await entity_handler.restore(entity_client, desk.entity_id, snapshot)

    assert err.value.outcome["reason"] == "rejected_by_home_assistant"
    assert err.value.outcome["apply_status"] == "not_applied"
    assert "light.desk" in str(err.value)
    entry = entity_registry.async_get(desk.entry_id)
    assert entry is not None
    assert (entry.entity_id, entry.name) == ("light.lamp", "Desk")


async def test_an_error_reply_after_the_component_write_was_sent_is_unknown(
    hass: HomeAssistant,
    entity_manager: bm.BackupManager,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """The write may have run, so Core's commands do not write it again."""
    path = await entity_snapshot(entity_manager, desk.entity_id)
    entity_registry.async_update_entity(desk.entity_id, name="Desk")

    with (
        crashing_on(hass, RESTORE, lambda msg: True),
        written(hass) as seen,
        pytest.raises(HomeAssistantCommandError) as err,
    ):
        await entity_manager.restore_snapshot(path.name)

    assert err.value.code == "unknown_error"
    assert vars(err.value)["restore_outcome"]["apply_status"] == "unknown"
    assert [len(seen[RESTORE]), len(seen[CORE_UPDATE])] == [1, 0]


async def test_no_answer_after_the_component_write_was_sent_is_unknown(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    entity_manager: bm.BackupManager,
    entity_registry: er.EntityRegistry,
    desk: Desk,
) -> None:
    """The component ran; only its reply is missing, so Core's commands do not
    write it again."""
    path = await entity_snapshot(entity_manager, desk.entity_id)
    entity_registry.async_update_entity(desk.entity_id, name="Desk")

    async with unanswered(hass, RESTORE, monkeypatch):
        with written(hass) as seen, pytest.raises(HomeAssistantCommandTimeout) as err:
            await entity_manager.restore_snapshot(path.name)

    assert vars(err.value)["restore_outcome"]["apply_status"] == "unknown"
    assert [len(seen[RESTORE]), len(seen[CORE_UPDATE])] == [1, 0]
