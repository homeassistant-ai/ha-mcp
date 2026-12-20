"""ha_config_set_yaml on a real ``hass`` with the File & YAML Tools entry set up.

The tool calls the component's ``edit_yaml_config`` service through the
server's client, and the component edits files in Core's config directory, a
temporary one of the test's own. Edits apply in one call unless a test turns
the confirmation step on; every write takes its mandatory snapshot under
``tmp_path``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant import config as hass_config
from homeassistant.components import frontend
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.requirements import RequirementsNotFound
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import yaml_edit_core
from ha_mcp import config
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import tools_yaml_config
from ha_mcp.tools.tools_yaml_config import YAML_PACKAGES_FLAG_BY_KEY, YamlConfigTools

from .._backup_core import backup_settings as backup_settings
from .._config_dir_yaml import setup_from_configuration, write_config_files
from .._tool_errors import error_body
from ._yaml_config_tool import (
    CONFIGURATION,
    PACKAGES,
    THEMES,
    _exists,
    _loaded,
    _read,
)
from ._yaml_config_tool import tool as tool

DASHBOARD = "mode: yaml\ntitle: Energy\nfilename: dashboards/energy.yaml\n"
TEMPLATE = "- sensor:\n    - name: Doubled\n      state: '{{ 2 * 2 }}'\n"
COMMAND_LINE = "- sensor:\n    name: Uptime\n    command: uptime\n"
UTILITY_METER = "monthly_energy:\n  source: sensor.energy\n  cycle: monthly\n"
THEME = "primary-color: '#000000'\n"
PACKAGE_CONTENT = {
    "automation": "- alias: Lights\n  triggers: []\n  actions: []\n",
    "script": "lights:\n  sequence: []\n",
    "scene": "- name: Evening\n  entities: {}\n",
}


def _yaml_files(folder: Path) -> list[Path]:
    return sorted(folder.rglob("*.yaml"))


def _indented(text: str, depth: int) -> str:
    return "".join(f"{' ' * depth}{line}\n" for line in text.splitlines())


async def _storage_dashboard(client: HomeAssistantClient, url_path: str) -> None:
    created = await client.send_websocket_message(
        {
            "type": "lovelace/dashboards/create",
            "url_path": url_path,
            "title": "Energy",
            "mode": "storage",
        }
    )
    assert created["success"], created


def _helper_advice(result: dict[str, Any]) -> list[str]:
    return [w for w in result.get("warnings", []) if "ha_config_set_helper" in w]


# ---------------------------------------------------------------------------
# YAML dashboards and the storage dashboards Core already serves
# ---------------------------------------------------------------------------


async def test_dashboard_a_storage_dashboard_already_serves_is_not_added(
    hass: HomeAssistant, tool: YamlConfigTools, core_client: HomeAssistantClient
) -> None:
    """Two dashboards on one url_path: Home Assistant would refuse the YAML one
    at the next restart."""
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(hass, "lovelace", {})
    await _storage_dashboard(core_client, "energy-dash")

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="lovelace.dashboards.energy-dash",
            action="add",
            content=DASHBOARD,
        )

    assert "A storage-mode dashboard already owns url_path 'energy-dash'" in str(
        refused.value
    )
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


async def test_dashboard_on_a_url_path_another_panel_serves_is_not_added(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Home Assistant would not register the YAML dashboard's panel at the next
    restart: the url_path is taken."""
    assert await async_setup_component(hass, "frontend", {})
    frontend.async_register_built_in_panel(
        hass, "iframe", frontend_url_path="router-admin"
    )

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="lovelace.dashboards.router-admin",
            action="add",
            content=DASHBOARD,
        )

    assert "panel 'router-admin'" in str(refused.value)
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


async def test_default_dashboard_is_replaced_by_a_yaml_dashboard(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Since top-level ``mode: yaml`` is gone, a YAML dashboard on the
    ``lovelace`` url_path is how the default dashboard is kept in YAML."""
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(hass, "lovelace", {})

    result = await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.lovelace", action="add", content=DASHBOARD
    )

    assert result["written"] is True
    written = await _loaded(hass, "configuration.yaml")
    assert written["lovelace"]["dashboards"]["lovelace"] == yaml.safe_load(DASHBOARD)


async def test_dashboard_is_added_beside_storage_dashboards_on_other_url_paths(
    hass: HomeAssistant, tool: YamlConfigTools, core_client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "frontend", {})
    assert await async_setup_component(hass, "lovelace", {})
    await _storage_dashboard(core_client, "other-dash")

    result = await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.energy-dash",
        action="add",
        content=DASHBOARD,
    )

    assert result["written"] is True
    written = await _loaded(hass, "configuration.yaml")
    assert written["lovelace"]["dashboards"]["energy-dash"] == yaml.safe_load(DASHBOARD)


async def test_yaml_dashboard_on_the_same_url_path_is_not_a_collision(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Rewriting an existing YAML dashboard's entry is an edit, not a second
    dashboard."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": "lovelace:\n  dashboards:\n    energy-dash:\n"
            + _indented("mode: yaml\ntitle: Old\nfilename: dashboards/old.yaml", 6)
        },
    )
    # lovelace first: the frontend would set it up without the dashboard.
    await setup_from_configuration(hass, "lovelace", "frontend")

    result = await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.energy-dash",
        action="replace",
        content=DASHBOARD,
    )

    assert result["written"] is True
    written = await _loaded(hass, "configuration.yaml")
    assert written["lovelace"]["dashboards"]["energy-dash"]["title"] == "Energy"


async def test_dashboard_is_added_while_the_frontend_is_not_loaded(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """With no frontend there is no panel to collide with; the entry is the
    user's to register."""
    result = await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.energy-dash", action="add", content=DASHBOARD
    )

    assert result["written"] is True
    assert (
        "energy-dash"
        in (await _loaded(hass, "configuration.yaml"))["lovelace"]["dashboards"]
    )


async def test_yaml_dashboard_entry_is_removable_while_a_storage_dashboard_owns_its_url_path(
    hass: HomeAssistant, tool: YamlConfigTools, core_client: HomeAssistantClient
) -> None:
    """Migrating a dashboard to storage mode ends with removing its YAML entry."""
    assert await async_setup_component(hass, "lovelace", {})
    await _storage_dashboard(core_client, "energy-dash")
    await write_config_files(
        hass,
        {
            "configuration.yaml": CONFIGURATION
            + "lovelace:\n  dashboards:\n    energy-dash:\n"
            + _indented(DASHBOARD, 6)
        },
    )

    result = await tool.ha_config_set_yaml(
        yaml_path="lovelace.dashboards.energy-dash", action="remove"
    )

    assert result["written"] is True
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


# ---------------------------------------------------------------------------
# The per-key settings for automation / script / scene in package files
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "file", "action"),
    [
        ("automation", "packages/automation.yaml", "add"),
        ("script", "packages/script.yaml", "add"),
        ("scene", "packages/scene.yaml", "add"),
        ("automation", "./packages/automation.yaml", "add"),
        ("scene", "packages/scene.yaml", "remove"),
    ],
)
async def test_package_key_turned_off_is_refused_with_how_to_turn_it_on(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    file: str,
    action: str,
) -> None:
    """Each key has its own setting, and the refusal names the one to turn on."""
    monkeypatch.setattr(backup_settings, YAML_PACKAGES_FLAG_BY_KEY[key], False)
    package = yaml.safe_dump({key: yaml.safe_load(PACKAGE_CONTENT[key])})
    await write_config_files(hass, {"configuration.yaml": PACKAGES, file: package})

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file=file,
            yaml_path=key,
            action=action,
            content=None if action == "remove" else PACKAGE_CONTENT[key],
        )

    assert f"'Allow {key} in package files'" in str(refused.value)
    assert await _read(hass, file) == package


async def test_package_key_settings_hold_in_a_package_folder_of_the_users_naming(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Home Assistant loads packages from whatever folder configuration.yaml
    names, so a key turned off stays off there too."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": "homeassistant:\n  packages: !include_dir_named rooms\n"
        },
    )
    monkeypatch.setattr(backup_settings, "enable_yaml_packages_scene", False)

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            file="rooms/evening.yaml",
            yaml_path="scene",
            action="add",
            content=PACKAGE_CONTENT["scene"],
        )
    applied = await tool.ha_config_set_yaml(
        file="rooms/lights.yaml",
        yaml_path="automation",
        action="add",
        content=PACKAGE_CONTENT["automation"],
    )

    assert "yaml_path key 'scene' is disabled" in str(refused.value)
    assert not await _exists(hass, "rooms/evening.yaml")
    assert applied["written"] is True
    assert (await _loaded(hass, "rooms/lights.yaml"))["automation"] == yaml.safe_load(
        PACKAGE_CONTENT["automation"]
    )


async def test_other_keys_are_written_with_every_package_key_turned_off(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for flag in YAML_PACKAGES_FLAG_BY_KEY.values():
        monkeypatch.setattr(backup_settings, flag, False)

    result = await tool.ha_config_set_yaml(
        yaml_path="template", action="add", content=TEMPLATE
    )

    assert result["written"] is True
    assert (await _loaded(hass, "configuration.yaml"))["template"] == yaml.safe_load(
        TEMPLATE
    )


async def test_package_only_key_in_configuration_yaml_is_pointed_at_a_package_file(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With its setting off the key is still refused for being in the wrong
    file, so the user learns where it belongs, not which setting to change."""
    monkeypatch.setattr(backup_settings, "enable_yaml_packages_automation", False)

    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="automation", action="add", content=PACKAGE_CONTENT["automation"]
        )

    assert "is only allowed in package files, not in configuration.yaml" in str(
        refused.value
    )
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


# ---------------------------------------------------------------------------
# Advice to use a storage-mode helper instead (#1720)
# ---------------------------------------------------------------------------


async def test_key_a_helper_can_replace_points_at_the_helper_tool(
    tool: YamlConfigTools,
) -> None:
    result = await tool.ha_config_set_yaml(
        yaml_path="utility_meter", action="add", content=UTILITY_METER
    )

    assert result["written"] is True
    assert any(
        "ha_config_set_helper(helper_type='utility_meter')" in w
        for w in _helper_advice(result)
    )


async def test_preview_points_at_the_helper_tool(
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The advice reaches the caller before anything is written."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", True)

    preview = await tool.ha_config_set_yaml(
        yaml_path="utility_meter", action="add", content=UTILITY_METER
    )

    assert preview["written"] is False
    assert any(
        "ha_config_set_helper(helper_type='utility_meter')" in w
        for w in _helper_advice(preview)
    )


async def test_platform_a_helper_can_replace_points_at_the_helper_tool(
    tool: YamlConfigTools,
) -> None:
    """Core lists statistics among its helper flows; YAML writes it as a
    ``sensor:`` platform, so the entry is matched by its ``platform``."""
    result = await tool.ha_config_set_yaml(
        yaml_path="sensor",
        action="add",
        content=(
            "- platform: statistics\n"
            "  name: mean_power\n"
            "  entity_id: sensor.power\n"
            "  state_characteristic: mean\n"
            "  max_age:\n"
            "    hours: 1\n"
        ),
    )

    assert result["written"] is True
    assert any(
        "ha_config_set_helper(helper_type='statistics')" in w
        for w in _helper_advice(result)
    )


@pytest.mark.parametrize(
    ("file", "yaml_path", "action", "content"),
    [
        pytest.param(
            "configuration.yaml", "command_line", "add", COMMAND_LINE, id="no-helper"
        ),
        pytest.param("themes/group.yaml", "group", "add", THEME, id="theme-name"),
        pytest.param(
            "configuration.yaml", "utility_meter", "remove", None, id="removal"
        ),
    ],
)
async def test_no_helper_advice_where_no_helper_replaces_the_edit(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    file: str,
    yaml_path: str,
    action: str,
    content: str | None,
) -> None:
    """A key no helper covers, a theme that happens to share a helper's name,
    and a removal draw no advice to create a helper."""
    await write_config_files(
        hass,
        {
            "configuration.yaml": CONFIGURATION
            + THEMES
            + "utility_meter:\n"
            + _indented(UTILITY_METER, 2)
        },
    )

    result = await tool.ha_config_set_yaml(
        file=file, yaml_path=yaml_path, action=action, content=content
    )

    assert result["written"] is True
    assert _helper_advice(result) == []


# ---------------------------------------------------------------------------
# The two-step confirmation (#1720)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("confirm", "written"), [(True, False), (False, True)])
async def test_confirmation_setting_decides_whether_the_first_call_writes(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
    confirm: bool,
    written: bool,
) -> None:
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", confirm)

    result = await tool.ha_config_set_yaml(
        yaml_path="template", action="add", content=TEMPLATE
    )

    assert result["written"] is written
    assert ("template" in await _loaded(hass, "configuration.yaml")) is written


async def test_confirm_token_from_the_preview_applies_the_edit(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", True)
    preview = await tool.ha_config_set_yaml(
        yaml_path="template", action="add", content=TEMPLATE
    )

    result = await tool.ha_config_set_yaml(
        yaml_path="template",
        action="add",
        content=TEMPLATE,
        confirm_token=preview["confirm_token"],
    )

    assert result["written"] is True
    assert (await _loaded(hass, "configuration.yaml"))["template"] == yaml.safe_load(
        TEMPLATE
    )


async def test_confirm_leg_leaves_out_the_skill_guidance_the_preview_carried(
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The caller read the guidance with the preview; repeating it on the
    confirm leg only costs tokens."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", True)
    preview = await tool.ha_config_set_yaml(
        yaml_path="command_line", action="add", content=COMMAND_LINE
    )

    applied = await tool.ha_config_set_yaml(
        yaml_path="command_line",
        action="add",
        content=COMMAND_LINE,
        confirm_token=preview["confirm_token"],
    )

    assert preview["skill_content"]
    assert applied["written"] is True
    assert "skill_content" not in applied


async def test_confirmation_turned_off_during_the_call_still_previews(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The preview skipped the mandatory backup; turning confirmation off while
    the call waits must not turn it into a write without one."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", True)
    turned_off: list[bool] = []

    async def turn_confirmation_off(*_args: Any) -> None:
        monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
        turned_off.append(True)

    monkeypatch.setattr(
        tools_yaml_config, "refuse_editing_hidden_yaml", turn_confirmation_off
    )

    result = await tool.ha_config_set_yaml(
        yaml_path="template", action="add", content=TEMPLATE
    )

    assert turned_off == [True]
    assert result["written"] is False
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


async def test_preview_takes_no_backup_and_the_confirm_leg_does(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A preview writes nothing, so a snapshot for it would list an edit that
    never happened among the user's backups."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", True)
    await write_config_files(
        hass,
        {"configuration.yaml": "command_line:\n" + _indented(COMMAND_LINE, 2)},
    )
    backups = Path(backup_settings.auto_backup_dir)

    preview = await tool.ha_config_set_yaml(
        yaml_path="command_line", action="replace", content="[]\n"
    )
    after_preview = await asyncio.to_thread(_yaml_files, backups)
    await tool.ha_config_set_yaml(
        yaml_path="command_line",
        action="replace",
        content="[]\n",
        confirm_token=preview["confirm_token"],
    )

    assert after_preview == []
    assert len(await asyncio.to_thread(_yaml_files, backups)) == 1


# ---------------------------------------------------------------------------
# Themes, extra write keys, and what an edit leaves alone
# ---------------------------------------------------------------------------


async def test_theme_reload_failure_is_reported_beside_the_written_theme(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """The file is written but Home Assistant still shows the old theme; the
    user needs to know the reload did not happen and which one it was."""

    async def _fail(call: ServiceCall) -> None:
        raise HomeAssistantError("boom")

    hass.services.async_register("frontend", "reload_themes", _fail)
    await write_config_files(hass, {"configuration.yaml": CONFIGURATION + THEMES})
    result = await tool.ha_config_set_yaml(
        file="themes/dark.yaml", yaml_path="dark", action="add", content=THEME
    )

    assert (await _loaded(hass, "themes/dark.yaml")) == {"dark": yaml.safe_load(THEME)}
    assert any(
        "a reload failed: boom (reloads run: frontend.reload_themes)" in w
        for w in result["warnings"]
    )


async def test_key_the_operator_allowed_is_writable(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting is free text: spaces, empty entries and repeats are what an
    operator types."""
    monkeypatch.setattr(
        backup_settings, "extra_yaml_write_keys", " alert2 , , foo,alert2 "
    )

    result = await tool.ha_config_set_yaml(
        yaml_path="foo", action="add", content="defaults: {}\n"
    )

    assert result["written"] is True
    assert (await _loaded(hass, "configuration.yaml"))["foo"] == {"defaults": {}}


async def test_key_off_the_allowlist_is_refused(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="foo", action="add", content="defaults: {}\n"
        )

    assert "Key 'foo' is not in the allowed list" in str(refused.value)
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


@pytest.mark.parametrize(
    "gap", ["", "\n"], ids=["directly-above", "blank-line-between"]
)
async def test_remove_keeps_the_comment_block_above_the_next_key(
    hass: HomeAssistant, tool: YamlConfigTools, gap: str
) -> None:
    """The tool promises to keep comments; a remove must take only the removed
    key's own lines, not the notes the user wrote above the key after it."""
    kept_head = "homeassistant:\n  name: Home\n\n"
    removed = (
        "command_line:\n  - sensor:\n      name: Uptime\n      command: uptime\n\n"
    )
    kept_tail = (
        "# Phone notifications\n"
        "# (set up by hand)\n" + gap + "notify:\n"
        "  - name: phone\n"
        "    platform: group\n"
        "    services: []\n"
    )
    await write_config_files(
        hass, {"configuration.yaml": kept_head + removed + kept_tail}
    )

    result = await tool.ha_config_set_yaml(yaml_path="command_line", action="remove")

    assert result["written"] is True
    assert await _read(hass, "configuration.yaml") == kept_head + kept_tail


# ---------------------------------------------------------------------------
# What Home Assistant loads after the write
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("key", "content", "at"),
    [
        pytest.param(
            "automation",
            "- id: broken\n  triggers:\n    - trigger: state\n  actions: []\n"
            "- id: fine\n  triggers:\n    - trigger: homeassistant\n"
            "      event: start\n  actions: []\n",
            "at 'triggers[0].entity_id'",
            id="automation",
        ),
        pytest.param(
            "script",
            "broken:\n  sequence:\n    - delay: soon\nfine:\n  sequence: []\n",
            "at 'sequence[0].delay'",
            id="script",
        ),
    ],
)
async def test_an_item_home_assistant_does_not_load_is_reported(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    key: str,
    content: str,
    at: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The file is written, but Home Assistant loads the broken item as an
    unavailable entity; its validation error names the field. The fine one is
    not reported, and the component's own log line leaves the list out (Core
    logs the items it refuses itself)."""
    await write_config_files(hass, {"configuration.yaml": PACKAGES})

    result = await tool.ha_config_set_yaml(
        file="packages/broken.yaml", yaml_path=key, action="add", content=content
    )

    assert result["written"] is True
    assert result["config_check"] == "warnings"
    [invalid] = result["config_check_invalid_items"]
    assert (invalid["domain"], invalid["id"]) == (key, "broken")
    assert invalid["validation_status"].startswith("failed_")
    assert at in invalid["validation_error"]
    assert "config_check_invalid_items" not in caplog.text


async def test_an_integration_configuration_home_assistant_refuses_is_not_written(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """The integration's own validation runs before the write, in Core's words."""
    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="shell_command", action="add", content="ring: [echo]\n"
        )

    assert (
        "Home Assistant refuses this configuration: Invalid config for "
        "'shell_command' at configuration.yaml, line 4: value should be a string "
        "for dictionary value 'shell_command->ring'"
    ) in str(refused.value)
    assert error_body(refused)["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


@pytest.mark.parametrize(
    ("content", "named"),
    [
        ("- platform: statistics\n  name: no_source\n", "statistics"),
        ("- platform: template.sensor\n", "template.sensor"),
        ("- platform: 1.5\n", "Home Assistant refuses"),
    ],
    ids=["schema", "dotted", "number"],
)
async def test_a_platform_home_assistant_refuses_is_not_written(
    hass: HomeAssistant, tool: YamlConfigTools, content: str, named: str
) -> None:
    """A platform entry is validated against the platform's own schema; a
    platform name with a dot is one Core's loader cannot look up."""
    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(yaml_path="sensor", action="add", content=content)

    assert "Home Assistant refuses this configuration" in str(refused.value)
    assert named in str(refused.value)
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


async def test_content_with_a_secret_that_does_not_exist_yet_is_written(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Core's loader cannot read it before secrets.yaml has the entry, so the
    post-write check reports it instead of a refusal."""
    result = await tool.ha_config_set_yaml(
        yaml_path="shell_command", action="add", content="ring: !secret ring_cmd\n"
    )

    assert result["written"] is True


async def test_a_template_entry_core_skips_is_written_and_its_reload_reports_it(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """Core's template validator logs an invalid entry and skips it instead of
    raising, so only the reload's log names it."""
    for domain in ("system_log", "template"):
        assert await async_setup_component(hass, domain, {})

    result = await tool.ha_config_set_yaml(
        yaml_path="template",
        action="add",
        content="- sensor:\n    - name: t\n      state: 'ok'\n      bogus: 1\n",
    )

    assert result["written"] is True
    assert result["reload_service"] == "template.reload"
    messages = [m for e in result["reload_log"] for m in e["message"]]
    assert any("Invalid config for 'template'" in m for m in messages), messages


async def test_add_without_content_is_refused(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(yaml_path="shell_command", action="add")

    body = error_body(refused)
    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "'content' is required for action 'add'" in body["error"]["message"]
    assert await _read(hass, "configuration.yaml") == CONFIGURATION


async def test_a_configuration_home_assistant_loads_checks_ok(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    result = await tool.ha_config_set_yaml(
        yaml_path="shell_command", action="add", content="ring: echo ring\n"
    )

    assert result["config_check"] == "ok"
    assert "config_check_warnings" not in result


async def test_a_key_with_a_label_is_validated_by_its_integration(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core reads the platforms under ``sensor extra:`` as ``sensor:`` ones."""
    monkeypatch.setattr(backup_settings, "extra_yaml_write_keys", "sensor extra")
    with pytest.raises(ToolError) as refused:
        await tool.ha_config_set_yaml(
            yaml_path="sensor extra",
            action="add",
            content="- platform: statistics\n  name: no_source\n",
        )

    assert "Home Assistant refuses this configuration" in str(refused.value)


@pytest.mark.parametrize(
    ("module", "missing", "key", "content"),
    [
        pytest.param(
            hass_config,
            "time_date",
            "sensor",
            "- platform: time_date\n",
            id="platform",
        ),
        pytest.param(
            yaml_edit_core,
            "shell_command",
            "shell_command",
            "ring: echo ring\n",
            id="integration",
        ),
    ],
)
async def test_an_integration_whose_requirements_do_not_install_is_written(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    monkeypatch: pytest.MonkeyPatch,
    module: Any,
    missing: str,
    key: str,
    content: str,
) -> None:
    """A requirement that does not install is a load failure, not a
    validation error; it is left to the post-write check."""
    real = module.async_get_integration_with_requirements

    async def _no_requirements(hass: HomeAssistant, domain: str) -> Any:
        if domain == missing:
            raise RequirementsNotFound(domain, ["unreachable==1"])
        return await real(hass, domain)

    monkeypatch.setattr(
        module, "async_get_integration_with_requirements", _no_requirements
    )

    result = await tool.ha_config_set_yaml(yaml_path=key, action="add", content=content)

    assert result["written"] is True


# ---------------------------------------------------------------------------
# The reloads a write runs
# ---------------------------------------------------------------------------


def _record_reloads(hass: HomeAssistant, domain: str, fail: bool = False) -> list[str]:
    """Register ``domain``.reload; the list fills with each call."""
    calls: list[str] = []

    async def _reload(call: ServiceCall) -> None:
        calls.append(call.service)
        if fail:
            raise HomeAssistantError("boom")

    hass.services.async_register(domain, "reload", _reload)
    return calls


@pytest.mark.parametrize(
    ("key", "content"),
    [
        pytest.param("sensor", "platform: time_date\n", id="single entry"),
        pytest.param(
            "sensor extra",
            "- platform: time_date\n- platform: time_date\n  display_options: [date]\n",
            id="labelled key, platform twice",
        ),
    ],
)
async def test_each_platform_the_key_names_is_reloaded_once(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    content: str,
) -> None:
    """Core reads a single entry as a list of one, and a labelled key (an
    operator's extra key) as the key itself."""
    monkeypatch.setattr(backup_settings, "extra_yaml_write_keys", key)
    calls = _record_reloads(hass, "time_date")

    result = await tool.ha_config_set_yaml(yaml_path=key, action="add", content=content)

    assert result["reload_service"] == "time_date.reload"
    assert calls == ["reload"]


async def test_a_platform_entry_is_reloaded_only_by_an_integration_with_that_platform(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """``automation`` has no sensor platform, so a sensor entry naming it must
    not reload every automation."""
    calls = _record_reloads(hass, "automation")

    result = await tool.ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: automation\n"
    )

    assert result["post_action"] == "restart_required"
    assert calls == []


async def test_a_platform_the_key_keeps_is_not_reloaded(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """An ``add`` appends: the entries already there are not reloaded, so
    their integrations keep their entities and any pending hand edits."""
    await tool.ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: time_date\n"
    )
    calls = _record_reloads(hass, "time_date")

    result = await tool.ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: automation\n"
    )

    assert result["written"] is True
    assert calls == []


async def test_removing_a_platform_reloads_it_and_names_the_reload_that_failed(
    hass: HomeAssistant, tool: YamlConfigTools
) -> None:
    """The removed entry's integration still holds its entities until it
    reloads; a failed reload is named in the reply and the warning."""
    await tool.ha_config_set_yaml(
        yaml_path="sensor", action="add", content="- platform: time_date\n"
    )
    calls = _record_reloads(hass, "time_date", fail=True)

    result = await tool.ha_config_set_yaml(yaml_path="sensor", action="remove")

    assert calls == ["reload"]
    assert result["post_action"] == "reload_available"
    assert result["reload_error"] == "time_date.reload: boom"
    assert any("time_date.reload: boom" in w for w in result["warnings"])


@pytest.mark.parametrize(
    "content", ["- platform: [a, b]\n", "- platform: a.b\n"], ids=["list", "dotted"]
)
async def test_a_platform_that_is_not_a_name_does_not_break_the_write(
    hass: HomeAssistant,
    tool: YamlConfigTools,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    """Under a key Core does not validate, ``platform`` can hold anything, and
    Core's loader raises ``ValueError`` for a name with a dot."""
    monkeypatch.setattr(backup_settings, "extra_yaml_write_keys", "notes")

    result = await tool.ha_config_set_yaml(
        yaml_path="notes", action="add", content=content
    )

    assert result["written"] is True
    assert result["post_action"] == "restart_required"
    assert "helper_equivalent" not in result
