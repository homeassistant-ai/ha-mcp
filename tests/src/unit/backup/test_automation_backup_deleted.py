"""Restoring an automation backup whose entity_id names nothing any more, on
real Core.

An automation snapshot is filed under the id the tool call named, often the
entity_id. Core drops that id when the automation is deleted or renamed; the
config id in the snapshot stays the same.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ha_mcp.backup_manager import BackupManager
from ha_mcp.client.rest_client import HomeAssistantClient

from .._automation_core import entity_id_of
from .._rest_client_config_core import config_client as config_client
from .._rest_client_config_core import load

HALL_ID = "1700000000002"
HALL = {"id": HALL_ID, "alias": "Hall lights", "triggers": [], "actions": []}


@pytest.fixture
async def snapshot_of_hall(
    hass: HomeAssistant,
    config_client: HomeAssistantClient,
    backup_manager: BackupManager,
) -> str:
    """A snapshot of the hall automation, taken by its entity_id."""
    await load(hass, "automation", [HALL])
    path = await backup_manager.maybe_snapshot(
        "automation", entity_id_of(hass, HALL_ID), force=True
    )
    assert path is not None
    return path.name


async def test_an_automation_deleted_by_entity_id_comes_back(
    hass: HomeAssistant,
    config_client: HomeAssistantClient,
    backup_manager: BackupManager,
    snapshot_of_hall: str,
) -> None:
    await config_client.delete_automation_config(entity_id_of(hass, HALL_ID))
    await hass.async_block_till_done()

    outcome = await backup_manager.restore_snapshot(snapshot_of_hall)
    await hass.async_block_till_done()

    restored = await config_client.get_automation_config(HALL_ID)
    assert restored["alias"] == "Hall lights"
    assert outcome["safety_backup"] is None
    assert "no longer exists" in outcome["warnings"][0]


async def test_a_renamed_automation_is_compared_backed_up_and_restored(
    hass: HomeAssistant,
    config_client: HomeAssistantClient,
    backup_manager: BackupManager,
    snapshot_of_hall: str,
) -> None:
    er.async_get(hass).async_update_entity(
        entity_id_of(hass, HALL_ID), new_entity_id="automation.corridor"
    )
    await config_client.upsert_automation_config({**HALL, "alias": "Changed"}, HALL_ID)
    await hass.async_block_till_done()

    _snapshot, current = await backup_manager.snapshot_comparison(snapshot_of_hall)
    outcome = await backup_manager.restore_snapshot(snapshot_of_hall)
    await hass.async_block_till_done()

    assert current is not None and current["alias"] == "Changed"
    restored = await config_client.get_automation_config(HALL_ID)
    assert restored["alias"] == "Hall lights"
    safety = backup_manager.read_snapshot(outcome["safety_backup"])
    assert safety["config"]["alias"] == "Changed"
