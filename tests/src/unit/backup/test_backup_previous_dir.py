"""``ha_manage_backup(from_previous_dir=True)``: the auto-backups an earlier
release kept in ``~/.local/share/ha_mcp/backups`` are listed, viewed, diffed
and restored from that folder, read-only, on real Core. A restore's safety
backup and every new backup go to the current folder."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp import backup_manager as bm
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient

from .._backup_core import backup_settings as backup_settings
from .._backup_core import manage_backup
from .._backup_core import snapshot_manager as snapshot_manager
from .._helper_tool_core import create_item, set_up


@pytest.fixture
def previous_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The pre-#2372 folder of this test's own home."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))
    folder = tmp_path / "xdg" / "ha_mcp" / "backups"
    folder.mkdir(parents=True)
    return folder


async def _select_kept_in(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    manager: bm.BackupManager,
    folder: Path,
) -> tuple[str, str]:
    """An input_select whose snapshot sits in ``folder``, then changed."""
    await set_up(hass, "input_select")
    item_id = await create_item(client, "input_select", {"options": ["a", "b"]})
    snapshot = await manager.maybe_snapshot("helper_input_select", item_id, force=True)
    assert snapshot is not None
    snapshot.rename(folder / snapshot.name)
    updated = await client.send_websocket_message(
        {
            "type": "input_select/update",
            "input_select_id": item_id,
            "name": "Later",
            "options": ["c"],
        }
    )
    assert updated["success"], updated
    return item_id, snapshot.name


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


async def _options(client: HomeAssistantClient, item_id: str) -> Any:
    listed = await client.send_websocket_message({"type": "input_select/list"})
    return next(i for i in listed["result"] if i["id"] == item_id)["options"]


async def test_a_snapshot_in_the_previous_folder_is_restored_from_it(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    snapshot_manager: bm.BackupManager,
    previous_dir: Path,
) -> None:
    item_id, name = await _select_kept_in(
        hass, core_client, snapshot_manager, previous_dir
    )
    call = {"scope": "edits", "from_previous_dir": True}

    listed = await manage_backup(core_client, action="list", **call)
    viewed = await manage_backup(core_client, action="view", backup_name=name, **call)
    diffed = await manage_backup(core_client, action="diff", backup_name=name, **call)
    restored = await manage_backup(
        core_client, action="restore", backup_name=name, **call
    )

    assert [b["name"] for b in listed["data"]["backups"]] == [name]
    assert listed["data"]["backup_dir"] == str(previous_dir)
    assert viewed["data"]["config"]["options"] == ["a", "b"]
    assert diffed["data"]["unchanged"] is False
    assert restored["success"] is True, restored
    assert await _options(core_client, item_id) == ["a", "b"]
    assert _names(previous_dir) == [name]
    current = list(snapshot_manager.backup_dir.glob("helper_input_select.*.yaml"))
    assert current, "the safety backup goes to the current folder"


@pytest.mark.parametrize("action", ["delete", "create"])
async def test_the_previous_folder_is_read_only(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    snapshot_manager: bm.BackupManager,
    previous_dir: Path,
    action: str,
) -> None:
    _, name = await _select_kept_in(hass, core_client, snapshot_manager, previous_dir)

    with pytest.raises(ToolError, match="from_previous_dir"):
        await manage_backup(
            core_client,
            scope="edits",
            action=action,
            backup_name=name,
            domain="helper_input_select",
            entity_id="x",
            from_previous_dir=True,
        )

    assert _names(previous_dir) == [name]


async def test_a_filtered_listing_of_the_previous_folder_finds_its_snapshot(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    snapshot_manager: bm.BackupManager,
    previous_dir: Path,
) -> None:
    item_id, name = await _select_kept_in(
        hass, core_client, snapshot_manager, previous_dir
    )

    call = {"scope": "edits", "domain": "helper_input_select", "entity_id": item_id}
    listed = await manage_backup(
        core_client, action="list", from_previous_dir=True, **call
    )
    current = await manage_backup(core_client, action="list", **call)

    assert [b["name"] for b in listed["data"]["backups"]] == [name]
    assert current["data"]["backups"] == []
    assert current["data"]["previous_dir"] == {
        "backup_dir": str(previous_dir),
        "count": 1,
    }


async def test_listing_the_previous_folder_reports_the_current_folders_state(
    core_client: HomeAssistantClient,
    backup_settings: Any,
    previous_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``enabled`` is the current folder's, checked as a plain list checks it."""
    blocked = tmp_path / "not-a-folder"
    blocked.write_text("x", encoding="utf-8")
    monkeypatch.setattr(backup_settings, "auto_backup_dir", str(blocked))

    previous = await manage_backup(
        core_client, scope="edits", action="list", from_previous_dir=True
    )
    current = await manage_backup(core_client, scope="edits", action="list")

    assert current["data"]["enabled"] is False
    assert previous["data"]["enabled"] is False


async def test_restoring_from_the_previous_folder_keeps_its_source(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup_settings: Any,
    previous_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the backup directory set to the previous folder, the restore's
    safety backup rotates a full history without deleting its own source."""
    monkeypatch.setattr(backup_settings, "auto_backup_dir", str(previous_dir))
    manager = bm.get_backup_manager(core_client, backup_settings)
    await set_up(hass, "input_select")
    item_id = await create_item(core_client, "input_select", {"options": ["a", "b"]})
    names = []
    for n in range(backup_settings.auto_backup_retain_per_entity):
        step = await core_client.send_websocket_message(
            {
                "type": "input_select/update",
                "input_select_id": item_id,
                "name": f"Step {n}",
                "options": [f"o{n}"],
            }
        )
        assert step["success"], step
        path = await manager.maybe_snapshot(
            "helper_input_select", f"input_select.{item_id}", force=True
        )
        assert path is not None
        names.append(path.name)
    oldest = sorted(names)[0]
    changed = await core_client.send_websocket_message(
        {
            "type": "input_select/update",
            "input_select_id": item_id,
            "name": "Later",
            "options": ["c"],
        }
    )
    assert changed["success"], changed

    restored = await manage_backup(
        core_client,
        scope="edits",
        action="restore",
        backup_name=oldest,
        from_previous_dir=True,
    )

    listed = await manage_backup(core_client, scope="edits", action="list")

    assert restored["success"] is True, restored
    assert oldest in _names(previous_dir)
    assert "previous_dir" not in listed["data"]
