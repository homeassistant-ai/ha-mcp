"""Enforce mode keeps ha_config_set_yaml off a file that defines a hidden item.

Both answers of the tool carry the file's text: the preview's diff and the
applied write's diff show the lines around the edited key, and the write's
pre-write snapshot keeps the whole file. While enforce mode hides a script,
scene or automation that a YAML file defines, an edit of that file is refused
before the component is asked and before a snapshot is taken.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp import backup_manager as bm
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import Settings
from ha_mcp.tools.tools_yaml_config import YamlConfigTools
from ha_mcp.visibility.model import VisibilityConfig

from .._backup_core import backup_settings as backup_settings
from .._backup_core import manage_backup
from .._config_dir_yaml import write_config_files
from .._core_setup import set_up_tools_entry
from .._visibility_core import enforce_hiding, error_code

HIDDEN = "script.secret_door"
CONFIGURATION = "script:\n  secret_door:\n    sequence: []\n"
SHELL_COMMAND = "ring: echo ring\n"


async def _read(hass: HomeAssistant, file: str = "configuration.yaml") -> str:
    return await hass.async_add_executor_job(Path(hass.config.path(file)).read_text)


@pytest.fixture
async def manager(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    backup_settings: Settings,
) -> bm.BackupManager:
    """The backup manager on a ``hass`` whose configuration.yaml defines the
    script, with the File & YAML Tools entry set up."""
    assert await async_setup_component(hass, "config", {})
    await set_up_tools_entry(hass)
    await write_config_files(hass, {"configuration.yaml": CONFIGURATION})
    return bm.get_backup_manager(component_core_client, backup_settings)


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_of_a_file_defining_a_hidden_item_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """The preview's diff, the write's diff and its snapshot would each show
    the hidden script's definition."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            yaml_path="shell_command", action="add", content=SHELL_COMMAND
        )

    assert error_code(excinfo) == "ENTITY_VISIBILITY_ENFORCED"
    assert await _read(hass) == CONFIGURATION
    assert [s for s in manager.list_snapshots() if s["domain"] == "yaml"] == []


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_of_a_package_file_defining_a_hidden_item_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """The check reads the file the edit targets, not configuration.yaml."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": "homeassistant:\n"
            "  packages: !include_dir_named packages\n",
            "packages/doors.yaml": CONFIGURATION,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            file="packages/doors.yaml",
            yaml_path="shell_command",
            action="add",
            content=SHELL_COMMAND,
        )

    assert error_code(excinfo) == "ENTITY_VISIBILITY_ENFORCED"
    assert await _read(hass, "packages/doors.yaml") == CONFIGURATION
    assert [s for s in manager.list_snapshots() if s["domain"] == "yaml"] == []


@pytest.mark.parametrize("confirm", [True, False], ids=["preview", "write"])
async def test_an_edit_while_the_configuration_does_not_load_is_refused(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
) -> None:
    """No edit counts as a repair: nothing tells which file defines the hidden
    item, and both answers show the file's lines."""
    broken = CONFIGURATION + "shell_command: !include missing.yaml\n"
    await write_config_files(hass, {"configuration.yaml": broken})
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)
    enforce_hiding(set_config, HIDDEN)

    with pytest.raises(ToolError) as excinfo:
        await YamlConfigTools(component_core_client).ha_config_set_yaml(
            yaml_path="input_boolean", action="add", content="door_open: {}\n"
        )

    assert error_code(excinfo) == "CONFIG_INVALID"
    assert await _read(hass) == broken


async def test_an_edit_of_a_file_defining_nothing_hidden_still_runs(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check refuses only a file that holds a hidden definition."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, "script.other_door")

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="add", content=SHELL_COMMAND
    )

    assert result["success"] is True
    assert "shell_command" in await _read(hass)


BROKEN = "    sequence:\n      - delay: soon\n"
PACKAGES = "homeassistant:\n  packages: !include_dir_named packages\n"
HIDDEN_BROKEN = {"packages/doors.yaml": "script:\n  secret_door:\n" + BROKEN}
FINE = "  other_door:\n    sequence: []\n"


@pytest.mark.parametrize(
    ("core", "scripts", "reported", "check"),
    [
        pytest.param(
            "",
            "script:\n  other_door:\n" + BROKEN,
            ["other_door"],
            "warnings",
            id="kept",
        ),
        pytest.param("", "script:\n" + FINE, [], "ok", id="only hidden"),
        pytest.param(
            "",
            "script:\n" + FINE + "rest_command:\n  ring: 5\n",
            [],
            "warnings",
            id="only hidden, with a warning",
        ),
        # An invalid core section stops the packages from merging, so here the
        # hidden script comes from scripts.yaml.
        pytest.param(
            "  unit_system: bogus\n",
            "script: !include scripts.yaml\n",
            [],
            "errors",
            id="only hidden, with an error",
        ),
    ],
)
async def test_the_post_write_check_leaves_out_a_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
    core: str,
    scripts: str,
    reported: list[str],
    check: str,
) -> None:
    """An edit of another file reports the items Core does not load by key,
    which the outbound scan does not match: the hidden one is left out."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES + core + scripts,
            "scripts.yaml": "secret_door:\n  sequence:\n    - delay: soon\n",
            **HIDDEN_BROKEN,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN)

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="add", content=SHELL_COMMAND
    )

    assert result["written"] is True
    assert result["config_check"] == check, result
    invalid = result.get("config_check_invalid_items", [])
    assert [item["id"] for item in invalid] == reported


async def test_a_restore_leaves_out_a_hidden_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    backup_settings: Settings,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restore of a YAML backup answers with the same check."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": PACKAGES + "shell_command:\n  " + SHELL_COMMAND,
            **HIDDEN_BROKEN,
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    enforce_hiding(set_config, HIDDEN)
    await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="shell_command", action="replace", content="knock: echo knock\n"
    )
    [taken] = [s for s in manager.list_snapshots() if s["domain"] == "yaml"]

    result = await manage_backup(
        component_core_client,
        scope="edits",
        action="restore",
        backup_name=taken["name"],
    )

    restored = result["data"]["result"]
    assert restored["config_check"] == "ok", restored
    assert "config_check_invalid_items" not in restored
