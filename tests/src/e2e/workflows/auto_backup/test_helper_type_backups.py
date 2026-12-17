"""
E2E: ha_config_set_helper backs up every helper type it edits (#2632).

A flow helper other than template is snapshotted from its options and
restored through its options flow; zone, a storage helper the backup family
used to skip, is restored through ``zone/update``, or created again when
ha_remove_zone removed it.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client

from ...utilities.assertions import MCPAssertions, assert_mcp_success, safe_call_tool
from ...utilities.forecast_solar import forecast_solar_entry
from ...utilities.topology import component_surface_available
from .test_capture_and_restore import (
    _HA_PROPAGATION_SETTLE_SECONDS,
    _wait_for_backup,
)


async def _restore(mcp: MCPAssertions, backup_name: str) -> dict:
    restored = await mcp.call_tool_success(
        "ha_manage_backup",
        {"scope": "edits", "action": "restore", "backup_name": backup_name},
    )
    assert restored["data"]["safety_backup"] is not None
    return restored


@pytest.mark.component_topology
@pytest.mark.helper
@pytest.mark.cleanup
async def test_utility_meter_edit_is_backed_up_and_restored(mcp_client: Client) -> None:
    async with MCPAssertions(mcp_client) as mcp:
        created = await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                "helper_type": "utility_meter",
                "name": f"E2E Backup Meter {uuid.uuid4().hex[:6]}",
                "config": {
                    "source": "sensor.outlet_1_power",
                    "cycle": "daily",
                    "periodically_resetting": True,
                },
            },
        )
        entry_id = created["data"]["entry_id"]
        try:
            await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "utility_meter",
                    "helper_id": entry_id,
                    "config": {"periodically_resetting": False},
                },
            )
            if not component_surface_available():
                # The options are read through the component; without it the
                # edit goes ahead, nothing partial is saved, and an explicit
                # capture says why it failed rather than "not found".
                target = {"domain": "helper_utility_meter", "entity_id": entry_id}
                listed = await mcp.call_tool_success(
                    "ha_manage_backup", {"scope": "edits", "action": "list", **target}
                )
                assert not listed.get("backups")
                refused = await mcp.call_tool_failure(
                    "ha_manage_backup",
                    {"scope": "edits", "action": "create", **target},
                )
                assert refused["error"]["code"] == "BACKUP_CAPTURE_FAILED"
                assert "utility_meter" in refused["error"]["message"]
                return
            backup_name = await _wait_for_backup(
                mcp_client, domain="helper_utility_meter", entity_id=entry_id
            )
            await _restore(mcp, backup_name)
            described = await mcp.call_tool_success(
                "ha_config_list_helpers",
                {
                    "helper_type": "utility_meter",
                    "describe": True,
                    "helper_id": entry_id,
                },
            )
            step = described["step"]
            # Core's flow tool lifts the shown value; its REST step (no
            # component) keeps it in the field's description.
            shown = {
                f["name"]: f["suggested_value"]
                if "suggested_value" in f
                else (f.get("description") or {}).get("suggested_value")
                for f in step.get("fields", step.get("data_schema") or [])
            }
            assert shown["periodically_resetting"] is True
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )


@pytest.mark.helper
@pytest.mark.cleanup
async def test_zone_edit_is_backed_up_and_restored(mcp_client: Client) -> None:
    name = f"e2e_zone_{uuid.uuid4().hex[:8]}"
    async with MCPAssertions(mcp_client) as mcp:
        created = await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                "helper_type": "zone",
                "name": name,
                "config": {"latitude": 52.1, "longitude": 4.3, "radius": 100},
            },
        )
        entity_id = created["entity_id"]
        try:
            await asyncio.sleep(_HA_PROPAGATION_SETTLE_SECONDS)
            await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "zone",
                    "helper_id": entity_id,
                    "config": {"radius": 250},
                },
            )
            backup_name = await _wait_for_backup(
                mcp_client, domain="helper_zone", entity_id=entity_id
            )
            await _restore(mcp, backup_name)
            state = await mcp.call_tool_success(
                "ha_get_state", {"entity_id": entity_id}
            )
            assert state["data"]["attributes"]["radius"] == 100
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entity_id, "helper_type": "zone", "confirm": True},
            )


async def _listed_item(mcp: MCPAssertions, helper_type: str, item_id: str) -> dict:
    listed = await mcp.call_tool_success(
        "ha_config_list_helpers", {"helper_type": helper_type}
    )
    return next(h for h in listed["helpers"] if h.get("id") == item_id)


@pytest.mark.helper
@pytest.mark.cleanup
@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
async def test_tag_edit_is_backed_up_and_restored(
    mcp_client: Client, ha_client: Any, named: bool
) -> None:
    """A real tag item carries more than the tool's fields (last_scanned,
    device_id); the whole item must round-trip through tag/update. A tag that
    was never named (scanned, or created in the UI) keeps no registry name:
    tag/list reports its "Tag <id>" default, which a restore must not pin."""
    tag_id = f"e2e-backup-tag-{uuid.uuid4().hex[:8]}"
    async with MCPAssertions(mcp_client) as mcp:
        if named:
            await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "tag",
                    "name": "E2E Backup Tag",
                    "config": {"tag_id": tag_id, "description": "front door"},
                },
            )
        else:
            created = await ha_client.send_websocket_message(
                {"type": "tag/create", "tag_id": tag_id, "description": "front door"}
            )
            assert created.get("success"), created
        try:
            await asyncio.sleep(_HA_PROPAGATION_SETTLE_SECONDS)
            await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "tag",
                    "helper_id": tag_id,
                    "config": {"description": "back door"},
                },
            )
            backup_name = await _wait_for_backup(
                mcp_client, domain="helper_tag", entity_id=tag_id
            )
            await _restore(mcp, backup_name)
            item = await _listed_item(mcp, "tag", tag_id)
            assert item["description"] == "front door"
            rows = await ha_client.send_websocket_message(
                {"type": "config/entity_registry/list"}
            )
            (entity,) = [r for r in rows["result"] if r.get("unique_id") == tag_id]
            assert entity["name"] == ("E2E Backup Tag" if named else None)
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": tag_id, "helper_type": "tag", "confirm": True},
            )


@pytest.mark.helper
@pytest.mark.cleanup
async def test_person_edit_is_backed_up_and_restored(mcp_client: Client) -> None:
    async with MCPAssertions(mcp_client) as mcp:
        created = await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                "helper_type": "person",
                "name": f"E2E Backup Person {uuid.uuid4().hex[:6]}",
                "config": {"picture": "/local/before.png"},
            },
        )
        entity_id = created["entity_id"]
        try:
            await asyncio.sleep(_HA_PROPAGATION_SETTLE_SECONDS)
            await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "person",
                    "helper_id": entity_id,
                    "config": {"picture": "/local/after.png"},
                },
            )
            backup_name = await _wait_for_backup(
                mcp_client, domain="helper_person", entity_id=entity_id
            )
            await _restore(mcp, backup_name)
            state = await mcp.call_tool_success(
                "ha_get_state", {"entity_id": entity_id}
            )
            assert state["data"]["attributes"]["entity_picture"] == "/local/before.png"
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entity_id, "helper_type": "person", "confirm": True},
            )


_PLANE = {"declination": 30, "azimuth": 180, "modules_power": 1000}
_PLANE_TITLE = "30° / 180° / 1000W"


async def _plane_titles(mcp: MCPAssertions, entry_id: str) -> dict[str, str]:
    listed = await mcp.call_tool_success(
        "ha_get_integration", {"entry_id": entry_id, "include_subentries": True}
    )
    return {s["subentry_id"]: s["title"] for s in listed["subentries"]}


async def _subentry_backup(
    mcp_client: Client, entry_id: str, subentry_id: str
) -> str | None:
    """The write's backup, or None where no component can read subentry data.

    Core lists subentries without their data, so without the component the
    write goes ahead and nothing partial is saved.
    """
    target = {
        "domain": "helper_config_subentry",
        "entity_id": f"{entry_id}/{subentry_id}",
    }
    if component_surface_available():
        return await _wait_for_backup(
            mcp_client, domain=target["domain"], entity_id=target["entity_id"]
        )
    listed = await mcp_client.call_tool(
        "ha_manage_backup", {"scope": "edits", "action": "list", **target}
    )
    assert not assert_mcp_success(listed, "list subentry backups").get("backups")
    return None


@pytest.fixture
async def solar_plane(
    mcp_client: Client, ha_client: Any
) -> AsyncIterator[tuple[str, str]]:
    """A Forecast.Solar entry and its plane subentry with fixed angles.

    The entry's first plane stays: it keeps the setup off the Forecast.Solar API.
    """
    async with forecast_solar_entry(ha_client, more_planes=True) as entry_id:
        step = await ha_client.start_config_subentry_flow(entry_id, "plane")
        for answers in ({}, _PLANE):
            step = await ha_client.submit_config_subentry_flow_step(
                step["flow_id"], answers
            )
        assert step.get("type") == "create_entry", step
        async with MCPAssertions(mcp_client) as mcp:
            titles = await _plane_titles(mcp, entry_id)
        (subentry_id,) = [sid for sid, t in titles.items() if t == _PLANE_TITLE]
        yield entry_id, subentry_id


@pytest.mark.component_topology
@pytest.mark.helper
@pytest.mark.cleanup
async def test_subentry_edit_is_backed_up_and_restored(
    mcp_client: Client, solar_plane: tuple[str, str]
) -> None:
    entry_id, subentry_id = solar_plane
    async with MCPAssertions(mcp_client) as mcp:
        # One form per call: the sources form as it stands, then the plane.
        plane = {
            "helper_type": "config_subentry",
            "entry_id": entry_id,
            "subentry_type": "plane",
            "subentry_id": subentry_id,
        }
        plane_form = await mcp.call_tool_success(
            "ha_config_set_helper", {**plane, "config": {}}
        )
        await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                **plane,
                "flow_id": plane_form["flow_id"],
                "config": {"modules_power": 1500},
            },
        )
        backup_name = await _subentry_backup(mcp_client, entry_id, subentry_id)
        if backup_name is None:
            return
        await _restore(mcp, backup_name)
        assert (await _plane_titles(mcp, entry_id))[subentry_id].endswith("1000W")


@pytest.mark.component_topology
@pytest.mark.helper
@pytest.mark.cleanup
async def test_deleted_subentry_is_backed_up_and_created_again(
    mcp_client: Client, solar_plane: tuple[str, str]
) -> None:
    entry_id, subentry_id = solar_plane
    async with MCPAssertions(mcp_client) as mcp:
        await mcp.call_tool_success(
            "ha_remove_helpers_integrations",
            {
                "target": entry_id,
                "helper_type": "config_subentry",
                "subentry_id": subentry_id,
                "confirm": True,
            },
        )
        backup_name = await _subentry_backup(mcp_client, entry_id, subentry_id)
        if backup_name is None:
            return
        # Nothing exists to take a safety backup of.
        restored = await mcp.call_tool_success(
            "ha_manage_backup",
            {"scope": "edits", "action": "restore", "backup_name": backup_name},
        )
        new_id = restored["data"]["result"]["subentry_id"]
        titles = await _plane_titles(mcp, entry_id)
        assert subentry_id not in titles
        assert titles[new_id] == _PLANE_TITLE
        assert len(titles) == 2, titles


@pytest.mark.cleanup
async def test_removed_zone_is_created_again_from_its_backup(
    mcp_client: Client,
) -> None:
    """Core's zone/update cannot restore a removed zone: the restore creates it."""
    name = f"e2e_zone_gone_{uuid.uuid4().hex[:8]}"
    async with MCPAssertions(mcp_client) as mcp:
        created = await mcp.call_tool_success(
            "ha_set_zone",
            {"name": name, "latitude": 52.2, "longitude": 4.4, "radius": 120},
        )
        zone_id = created["zone_id"]
        try:
            await asyncio.sleep(_HA_PROPAGATION_SETTLE_SECONDS)
            await mcp.call_tool_success("ha_remove_zone", {"zone_id": zone_id})
            backup_name = await _wait_for_backup(
                mcp_client, domain="zone", entity_id=zone_id
            )
            restored = await mcp.call_tool_success(
                "ha_manage_backup",
                {"scope": "edits", "action": "restore", "backup_name": backup_name},
            )
            assert restored["data"]["result"]["restore_mode"] == "recreated", restored
            listed = await mcp.call_tool_success("ha_get_zone", {})
            zone = next((z for z in listed["zones"] if z.get("name") == name), None)
            assert zone is not None and zone["radius"] == 120, listed
        finally:
            await safe_call_tool(mcp_client, "ha_remove_zone", {"zone_id": zone_id})
