"""``ha_dev_manage_mcp_server``: the server-settings matrix and backup config.

The dev tools run on the server's client connected to a real ``hass``; what
they change lands in the per-test data dir (``_dev_tool_env``), or, in an
add-on, at the Supervisor upstream (``_tools_dev_core.supervisor``).
"""

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import anyio
import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ha_mcp import settings_transfer as transfer
from ha_mcp._vendor.fastmcp import Client
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import (
    BACKUP_OVERRIDE_FIELDS,
    get_global_settings,
    reset_embedded_connection,
    reset_global_settings,
    set_embedded_connection,
)
from ha_mcp.tools.tools_dev import FEATURE_FLAG, DevTools

from ._dev_tool_env import _isolated_env as _isolated_env
from ._file_services import make_file_service
from ._real_server import build_server
from ._tools_dev_core import (
    Supervisor,
    override_path,
    settings_rows,
    stored_overrides,
    write_overrides,
)
from ._tools_dev_core import dev_tools as dev_tools
from ._tools_dev_core import served as served
from ._tools_dev_core import supervisor as supervisor


@pytest.mark.parametrize(
    ("switch", "registered"), [("off", False), ("env", True), ("web_ui", True)]
)
async def test_the_dev_tool_exists_only_once_dev_mode_is_switched_on(
    switch: str,
    registered: bool,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Off by default; on through the env var or the web UI's saved toggle."""
    if switch == "env":
        monkeypatch.setenv(FEATURE_FLAG, "true")
    elif switch == "web_ui":
        write_overrides({"enable_dev_mode": True})
    monkeypatch.setenv("ENABLE_TOOL_SEARCH", "false")
    server = build_server(monkeypatch, core_client)

    async with Client(server.mcp) as session:
        listed = {tool.name: tool for tool in await session.list_tools()}

    assert ("ha_dev_manage_mcp_server" in listed) is registered
    if registered:
        hints = listed["ha_dev_manage_mcp_server"].annotations
        assert hints is not None and hints.openWorldHint is False


class TestSettingsMatrix:
    async def test_list_shows_the_dev_toggle_in_the_developer_section(
        self, dev_tools: DevTools
    ) -> None:
        rows = await settings_rows(dev_tools)
        row = rows["enable_dev_mode"]
        assert row["section"] == "developer"
        assert row["value"] is False
        assert rows["log_level"]["editable"] is True

    async def test_list_never_shows_the_long_lived_token(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HOMEASSISTANT_TOKEN", "super-secret-token")
        reset_global_settings()
        rows = await settings_rows(dev_tools)
        assert rows["homeassistant_token"]["value"] == "*****"
        assert "super-secret-token" not in str(rows)

    async def test_set_saves_the_value_where_the_web_ui_saves_it(
        self, dev_tools: DevTools
    ) -> None:
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="log_level", value="DEBUG"
        )
        assert result["data"]["restart_required"] is True
        assert result["data"]["mode"] == "file"
        assert stored_overrides() == {"log_level": "DEBUG"}
        assert get_global_settings().log_level == "DEBUG"

    async def test_set_keeps_the_other_saved_settings(
        self, dev_tools: DevTools
    ) -> None:
        write_overrides({"hacs_refresh_after_update": True})
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="log_level", value="ERROR"
        )
        assert stored_overrides() == {
            "hacs_refresh_after_update": True,
            "log_level": "ERROR",
        }

    async def test_set_refuses_a_setting_pinned_by_its_env_var(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        reset_global_settings()
        with pytest.raises(ToolError, match="set via LOG_LEVEL env var"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="log_level", value="DEBUG"
            )

    async def test_set_refuses_an_unknown_setting(self, dev_tools: DevTools) -> None:
        with pytest.raises(ToolError, match="Unknown setting"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="no_such_setting", value=1
            )

    async def test_the_embedded_server_neither_lists_nor_saves_an_external_only_setting(
        self, dev_tools: DevTools, core_client: HomeAssistantClient
    ) -> None:
        """``legacy_component_fallback`` is an external server's setting."""
        external = await settings_rows(dev_tools)
        set_embedded_connection(core_client.base_url, core_client.token)
        try:
            embedded = await settings_rows(dev_tools)
            with pytest.raises(ToolError, match="Unknown setting"):
                await dev_tools.ha_dev_manage_mcp_server(
                    action="set", setting="legacy_component_fallback", value=True
                )
        finally:
            reset_embedded_connection()

        assert external.keys() - embedded.keys() == {"legacy_component_fallback"}

    async def test_set_refuses_a_display_only_setting(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Set in the environment, the setting is refused as pinned instead.
        monkeypatch.delenv("HOMEASSISTANT_URL", raising=False)
        with pytest.raises(ToolError, match="display-only"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="homeassistant_url", value="http://x"
            )

    @pytest.mark.parametrize(
        ("setting", "value", "refusal"),
        [
            ("fuzzy_threshold", 500, "between"),
            ("log_level", "VERBOSE", "one of"),
            ("hacs_refresh_after_update", 3.14, "expects bool"),
            ("mcp_server_name", "a\x00b", "null byte"),
            ("fuzzy_threshold", "many", "expects int"),
            ("individual_config_timeout", "nan", "between"),
            ("individual_config_timeout", "inf", "between"),
        ],
    )
    async def test_set_refuses_a_value_the_setting_cannot_hold(
        self, dev_tools: DevTools, setting: str, value: Any, refusal: str
    ) -> None:
        with pytest.raises(ToolError, match=refusal):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting=setting, value=value
            )
        assert not override_path().exists()

    @pytest.mark.parametrize(
        ("setting", "value", "refusal"),
        [
            ("enable_strict_mandatory_bps", True, "enable_mandatory_bps"),
            ("ipv6_allowed_networks", "not-a-network", "network"),
            ("strict_bps_ungated_tools", "ha_call_servce", "ha_call_servce"),
        ],
    )
    async def test_set_refuses_what_the_settings_page_refuses(
        self, dev_tools: DevTools, setting: str, value: Any, refusal: str
    ) -> None:
        """This tool used to save both, with checks of its own: strict mode
        without the mode it hardens, and a network the server cannot parse. A
        mistyped tool would stay gated, with only the server log to say so."""
        saved = {
            "enable_mandatory_bps": False,
            "enable_strict_mandatory_bps": False,
        }
        write_overrides(saved)
        reset_global_settings()
        with pytest.raises(ToolError, match=refusal):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting=setting, value=value
            )
        assert stored_overrides() == saved

    @pytest.mark.parametrize("value", ["false", "False", "\u00a0false "])
    async def test_set_accepts_a_stringified_bool(
        self, dev_tools: DevTools, value: str
    ) -> None:
        """Some MCP clients send booleans as strings. Read as a string, "False"
        would count as switching the sub-flag on."""
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="enable_code_mode", value=value
        )
        assert stored_overrides() == {"enable_code_mode": False}

    @pytest.mark.parametrize(
        ("setting", "value", "stored"),
        [
            ("fuzzy_threshold", "061", 61),
            ("code_mode_max_duration", "+2.", 2.0),
            ("mcp_server_name", "42", "42"),
        ],
    )
    async def test_set_reads_a_number_sent_as_text_by_the_settings_type(
        self, dev_tools: DevTools, setting: str, value: str, stored: float | str
    ) -> None:
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting=setting, value=value
        )
        assert stored_overrides() == {setting: stored}

    async def test_a_pinned_beta_flag_names_its_env_var_not_the_beta_master(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Switching the master on would not unlock it."""
        monkeypatch.setenv("ENABLE_CODE_MODE", "false")
        reset_global_settings()
        with pytest.raises(ToolError, match="ENABLE_CODE_MODE"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="enable_code_mode", value=True
            )

    async def test_a_beta_sub_flag_needs_the_beta_master_first(
        self, dev_tools: DevTools
    ) -> None:
        with pytest.raises(ToolError, match="beta"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="enable_filesystem_tools", value=True
            )
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="enable_beta_features", value=True
        )
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="enable_filesystem_tools", value=True
        )
        assert result["data"]["applied"] == {"enable_filesystem_tools": True}

    async def test_a_parent_saved_by_another_process_counts(
        self, dev_tools: DevTools
    ) -> None:
        """In stdio mode the settings page is a process of its own: what it
        saves is in the file, not in this process's cached settings."""
        get_global_settings()
        write_overrides({"enable_beta_features": True})
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="enable_code_mode", value=True
        )
        get_global_settings()
        saved = {"enable_beta_features": False, "enable_code_mode": False}
        write_overrides(saved)
        with pytest.raises(ToolError, match="enable_beta_features"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="enable_code_mode", value=True
            )
        assert stored_overrides() == saved

    async def test_an_empty_text_is_a_value(self, dev_tools: DevTools) -> None:
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="ipv6_allowed_networks", value=""
        )
        assert stored_overrides() == {"ipv6_allowed_networks": ""}

    async def test_every_unusable_argument_is_named_in_one_refusal(
        self, dev_tools: DevTools
    ) -> None:
        with pytest.raises(ToolError) as refused:
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="", token="secret-token", state="disabled"
            )
        message = json.loads(str(refused.value))["error"]["message"]
        for name in ("setting", "value", "token", "state"):
            assert f"'{name}'" in message
        assert "secret-token" not in str(refused.value)

    async def test_an_argument_the_action_does_not_take_stops_the_call(
        self, dev_tools: DevTools
    ) -> None:
        """reset with a value used to drop the stored value and report success,
        though the call names a value to store."""
        write_overrides({"log_level": "DEBUG"})
        reset_global_settings()
        with pytest.raises(ToolError, match="'value' does not apply"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="reset", setting="log_level", value="ERROR"
            )
        assert stored_overrides() == {"log_level": "DEBUG"}

    async def test_an_empty_text_left_in_an_unused_argument_is_no_argument(
        self, dev_tools: DevTools
    ) -> None:
        """Some clients fill every text argument they leave out with ""."""
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="log_level", value="DEBUG", tool="", token=""
        )
        assert result["success"] is True
        with pytest.raises(ToolError, match="'value' does not apply"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="reset", setting="log_level", value=""
            )
        assert stored_overrides() == {"log_level": "DEBUG"}

    async def test_false_is_an_argument_too(self, dev_tools: DevTools) -> None:
        with pytest.raises(ToolError, match="'gated' does not apply"):
            await dev_tools.ha_dev_manage_mcp_server(action="list", gated=False)

    async def test_reset_returns_the_setting_to_its_default(
        self, dev_tools: DevTools
    ) -> None:
        await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="log_level", value="DEBUG"
        )
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="reset", setting="log_level"
        )
        assert result["data"]["removed_override"] is True
        assert result["data"]["restart_required"] is True
        assert "log_level" not in stored_overrides()
        assert get_global_settings().log_level == "INFO"

    async def test_a_setting_the_server_follows_at_once_asks_for_no_restart(
        self, dev_tools: DevTools
    ) -> None:
        """An agent told to restart after switching the dashboard card check
        restarts the server for nothing: the next save already follows it."""
        saved = await dev_tools.ha_dev_manage_mcp_server(
            action="set", setting="dashboard_card_check", value=False
        )
        assert get_global_settings().dashboard_card_check is False
        reset = await dev_tools.ha_dev_manage_mcp_server(
            action="reset", setting="dashboard_card_check"
        )

        rows = await settings_rows(dev_tools)
        assert rows["dashboard_card_check"]["restart_required"] is False
        assert saved["data"]["restart_required"] is False
        assert reset["data"]["removed_override"] is True
        assert reset["data"]["restart_required"] is False
        assert get_global_settings().dashboard_card_check is True

    async def test_reset_of_a_setting_never_saved_changes_nothing(
        self, dev_tools: DevTools
    ) -> None:
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="reset", setting="log_level"
        )
        assert result["data"]["removed_override"] is False
        assert not override_path().exists()

    async def test_reset_points_at_the_env_var_that_pins_the_setting(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "INFO")
        reset_global_settings()
        with pytest.raises(ToolError, match="env var"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="reset", setting="log_level"
            )

    async def test_overlapping_sets_both_land(self, dev_tools: DevTools) -> None:
        """The config write lock keeps one write from clobbering the other."""
        await asyncio.gather(
            dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="log_level", value="DEBUG"
            ),
            dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="hacs_refresh_after_update", value=True
            ),
        )
        assert stored_overrides() == {
            "log_level": "DEBUG",
            "hacs_refresh_after_update": True,
        }


class TestUnreadableOverrideFile:
    """A set must never overwrite saved settings it could not read."""

    async def test_a_corrupt_file_is_kept_for_inspection(
        self, dev_tools: DevTools
    ) -> None:
        override_path().write_text("not json {{{")
        with pytest.raises(ToolError, match="not valid"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="log_level", value="DEBUG"
            )
        assert override_path().read_text() == "not json {{{"

    async def test_a_file_that_cannot_be_read_is_not_replaced(
        self, dev_tools: DevTools
    ) -> None:
        override_path().mkdir()
        with pytest.raises(ToolError, match="refusing to overwrite"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set", setting="log_level", value="DEBUG"
            )
        assert override_path().is_dir()

    async def test_a_reset_that_cannot_be_saved_is_an_error(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_overrides({"log_level": "DEBUG"})
        reset_global_settings()
        monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("disk full")))
        with pytest.raises(ToolError, match="disk full"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="reset", setting="log_level"
            )
        assert stored_overrides() == {"log_level": "DEBUG"}


class TestAddonSettings:
    """In an add-on, add-on options are saved through the Supervisor."""

    async def test_set_saves_the_option_and_keeps_the_others(
        self, served: DevTools, supervisor: Supervisor
    ) -> None:
        supervisor.options = {"enable_tool_search": False, "log_level": "info"}
        result = await served.ha_dev_manage_mcp_server(
            action="set", setting="enable_tool_search", value=True
        )
        assert result["data"]["mode"] == "addon"
        assert supervisor.saved == [{"enable_tool_search": True, "log_level": "info"}]
        assert not override_path().exists()

    @pytest.mark.parametrize(
        ("parent", "child"),
        [
            ("enable_mandatory_bps", "enable_strict_mandatory_bps"),
            ("enable_beta_features", "enable_code_mode"),
        ],
    )
    async def test_a_setting_saves_under_a_parent_saved_since_the_start(
        self,
        served: DevTools,
        supervisor: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        parent: str,
        child: str,
    ) -> None:
        """The app reads its options at the start, so the running settings
        still hold the old parent."""
        for name in (parent, child):
            monkeypatch.setenv(name.upper(), "false")
        reset_global_settings()
        supervisor.options = {parent: False, child: False}
        with pytest.raises(ToolError, match=parent):
            await served.ha_dev_manage_mcp_server(
                action="set", setting=child, value=True
            )
        for name in (parent, child):
            await served.ha_dev_manage_mcp_server(
                action="set", setting=name, value=True
            )
        assert supervisor.options == {parent: True, child: True}

    async def test_set_reports_the_supervisors_refusal(
        self, served: DevTools, supervisor: Supervisor
    ) -> None:
        supervisor.refusal = f"schema says no: {'x' * 2000} the end"
        with pytest.raises(ToolError) as refused:
            await served.ha_dev_manage_mcp_server(
                action="set", setting="enable_tool_search", value=True
            )
        assert supervisor.refusal in str(refused.value)

    async def test_set_reports_why_the_options_could_not_be_read(
        self, served: DevTools, supervisor: Supervisor
    ) -> None:
        supervisor.info_refusal = f"not now: {'x' * 2000} the end"
        with pytest.raises(ToolError) as refused:
            await served.ha_dev_manage_mcp_server(
                action="set", setting="enable_tool_search", value=True
            )
        assert supervisor.info_refusal in str(refused.value)
        assert supervisor.saved == []

    async def test_set_asks_the_supervisor_nothing_about_a_setting_kept_in_the_file(
        self, served: DevTools, supervisor: Supervisor
    ) -> None:
        await served.ha_dev_manage_mcp_server(
            action="set", setting="fuzzy_threshold", value=61
        )
        assert stored_overrides() == {"fuzzy_threshold": 61}
        assert supervisor.reads == 0

    @pytest.mark.parametrize("action", ["list", "list_tools"])
    async def test_a_list_says_when_the_saved_options_could_not_be_read(
        self, served: DevTools, supervisor: Supervisor, action: Any
    ) -> None:
        supervisor.options = {"tool_search_max_results": 6}
        answered = await served.ha_dev_manage_mcp_server(action=action)
        assert "warnings" not in answered

        supervisor.info_refusal = "the Supervisor is restarting"
        stale = await served.ha_dev_manage_mcp_server(action=action)
        (warning,) = stale["warnings"]
        assert "from the last start" in warning
        assert supervisor.info_refusal in warning
        assert supervisor.info_refusal not in str(stale["data"])

    @pytest.mark.parametrize("action", ["list", "list_tools"])
    async def test_a_list_outside_the_app_warns_about_no_options(
        self, served: DevTools, action: Any
    ) -> None:
        assert "warnings" not in await served.ha_dev_manage_mcp_server(action=action)

    async def test_reset_points_at_the_add_on_configuration(
        self, dev_tools: DevTools, supervisor: Supervisor
    ) -> None:
        with pytest.raises(ToolError, match="add-on"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="reset", setting="enable_tool_search"
            )
        assert supervisor.saved == []


class TestBackupConfig:
    @pytest.fixture(autouse=True)
    def _no_backup_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Clear auto-backup env vars (e.g. from tests/.env.test), which pin
        the fields they name."""
        for _field, env_name, _ftype in BACKUP_OVERRIDE_FIELDS:
            monkeypatch.delenv(env_name, raising=False)
        reset_global_settings()

    async def test_get_lists_the_editable_fields(self, dev_tools: DevTools) -> None:
        result = await dev_tools.ha_dev_manage_mcp_server(action="get_backup_config")
        fields = {f["field"]: f for f in result["data"]["fields"]}
        assert fields["enable_auto_backup"]["editable"] is True

    async def test_set_applies_live_without_a_restart(
        self, dev_tools: DevTools
    ) -> None:
        result = await dev_tools.ha_dev_manage_mcp_server(
            action="set_backup_config", backup={"enable_auto_backup": False}
        )
        assert result["data"]["applied"] == {"enable_auto_backup": False}
        assert result["data"]["restart_required"] is False
        assert get_global_settings().enable_auto_backup is False

    async def test_set_refuses_a_field_pinned_by_its_env_var(
        self, dev_tools: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
        reset_global_settings()
        with pytest.raises(ToolError, match="ENABLE_AUTO_BACKUP"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set_backup_config", backup={"enable_auto_backup": False}
            )

    async def test_set_refuses_an_out_of_range_value(self, dev_tools: DevTools) -> None:
        with pytest.raises(ToolError, match="must be"):
            await dev_tools.ha_dev_manage_mcp_server(
                action="set_backup_config",
                backup={"auto_backup_throttle_minutes": 99999},
            )

    async def test_set_needs_the_fields_to_change(self, dev_tools: DevTools) -> None:
        with pytest.raises(ToolError, match="'backup'"):
            await dev_tools.ha_dev_manage_mcp_server(action="set_backup_config")

    async def test_in_an_add_on_set_saves_through_the_supervisor(
        self,
        served: DevTools,
        supervisor: Supervisor,
    ) -> None:
        result = await served.ha_dev_manage_mcp_server(
            action="set_backup_config", backup={"enable_auto_backup": False}
        )
        assert supervisor.saved == [{"enable_auto_backup": False}]
        assert result["data"]["mode"] == "addon"
        assert result["data"]["restart_required"] is True


class TestSettingsTransfer:
    async def test_an_export_restores_the_settings_it_was_taken_from(
        self, served: DevTools
    ) -> None:
        write_overrides({"redact_secrets": True})
        settings_file = await _exported(served)
        assert settings_file["contains_credentials"] is False
        write_overrides({"redact_secrets": False})

        result = await served.ha_dev_manage_mcp_server(
            action="import_settings", settings_file=settings_file
        )

        assert result == {
            "success": True,
            "data": {"restart_required": True, "restart": "server", "skipped": []},
        }
        assert stored_overrides() == {"redact_secrets": True}

    async def test_an_unusable_file_is_refused_as_invalid_configuration(
        self, served: DevTools
    ) -> None:
        with pytest.raises(ToolError, match="invalid_backup"):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file={"format": "other"}
            )
        with pytest.raises(ToolError, match="'settings_file' is required"):
            await served.ha_dev_manage_mcp_server(action="import_settings")

    async def test_an_agent_import_keeps_the_human_only_settings(
        self, served: DevTools
    ) -> None:
        write_overrides({"custom_instructions": "set by a person"})
        settings_file = await _exported(served)
        settings_file["server_settings"]["features"] = {
            "custom_instructions": "from the file",
            "redact_secrets": True,
        }

        await served.ha_dev_manage_mcp_server(
            action="import_settings", settings_file=settings_file
        )

        assert stored_overrides() == {
            "custom_instructions": "set by a person",
            "redact_secrets": True,
        }

    async def test_an_agent_import_of_a_policy_needs_policy_access(
        self, served: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        settings_file = await _exported(served)
        settings_file["server_settings"]["policy"] = {"wait_seconds": 12}

        with pytest.raises(ToolError, match="security-policy access is disabled"):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file=settings_file
            )
        monkeypatch.setenv("HAMCP_DEV_SECURITY_POLICY_ACCESS", "true")
        reset_global_settings()
        await served.ha_dev_manage_mcp_server(
            action="import_settings", settings_file=settings_file
        )
        exported = await _exported(served)
        assert exported["server_settings"]["policy"]["wait_seconds"] == 12

    async def test_a_revocation_just_before_the_import_commits_holds(
        self, served: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_overrides({"dev_tools_security_policy_access": True})
        settings_file = await _exported(served)
        settings_file["server_settings"]["policy"] = {"wait_seconds": 12}
        restore = transfer.restore_server_settings

        def revoke_then_restore(*args: Any, **kwargs: Any) -> Any:
            # A person turns access off while the import is under way.
            write_overrides({"dev_tools_security_policy_access": False})
            return restore(*args, **kwargs)

        monkeypatch.setattr(transfer, "restore_server_settings", revoke_then_restore)
        with pytest.raises(ToolError, match="security-policy access is disabled"):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file=settings_file
            )

        assert stored_overrides() == {"dev_tools_security_policy_access": False}

    async def test_a_cancelled_import_still_finishes_as_one_transaction(
        self, hass: HomeAssistant, served: DevTools, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HAMCP_DEV_SECURITY_POLICY_ACCESS", "true")
        reset_global_settings()
        await make_file_service(hass, allowed="pyscript")
        settings_file = await _exported(served)
        settings_file["entries"]["tools"] = {
            "allowed_dirs": ["www"],
            "extra_yaml_keys": ["mqtt"],
        }
        first_written, release, returned = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )
        save = Store.async_save

        async def pause_after_the_first_write(store: Store, data: Any) -> None:
            await save(store, data)
            if data == {"paths": ["www"]}:
                first_written.set()
                await release.wait()

        monkeypatch.setattr(Store, "async_save", pause_after_the_first_write)
        scopes: list[anyio.CancelScope] = []

        async def call() -> None:
            with anyio.CancelScope() as scope:
                scopes.append(scope)
                try:
                    await served.ha_dev_manage_mcp_server(
                        action="import_settings", settings_file=settings_file
                    )
                finally:
                    returned.set()

        try:
            async with anyio.create_task_group() as calls:
                calls.start_soon(call)
                await first_written.wait()
                # The MCP server cancels a tool call through an anyio cancel scope.
                scopes[0].cancel()
                await asyncio.sleep(0.3)
                # The call waits for the import it started instead of leaving it half done.
                assert not returned.is_set()
                release.set()
                with anyio.fail_after(10):
                    await returned.wait()
        finally:
            release.set()
        await hass.async_block_till_done()

        exported = await _exported(served)
        assert exported["entries"]["tools"] == {
            "allowed_dirs": ["www"],
            "extra_yaml_keys": ["mqtt"],
        }


class TestSettingsTransferInTheApp:
    """In the app, the human-only settings and the policy switch are options."""

    async def test_an_agent_import_leaves_the_human_only_options_alone(
        self, supervisor: Supervisor, served: DevTools
    ) -> None:
        supervisor.options = {
            "custom_instructions": "set by a person",
            "redact_secrets": False,
        }
        settings_file = await _exported(served)
        settings_file["server_settings"]["features"] = {
            "custom_instructions": "from the file",
            "redact_secrets": True,
        }

        await served.ha_dev_manage_mcp_server(
            action="import_settings", settings_file=settings_file
        )

        assert supervisor.saved == [
            {"custom_instructions": "set by a person", "redact_secrets": True}
        ]

    async def test_a_refused_import_carries_the_supervisors_answer(
        self, supervisor: Supervisor, served: DevTools
    ) -> None:
        supervisor.options = {"redact_secrets": False}
        settings_file = await _exported(served)
        settings_file["server_settings"]["features"] = {"redact_secrets": True}
        supervisor.refusal = "expected a boolean for redact_secrets"
        with pytest.raises(ToolError, match=supervisor.refusal):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file=settings_file
            )

    async def test_an_import_that_cannot_be_undone_still_says_why_it_failed(
        self,
        supervisor: Supervisor,
        served: DevTools,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        supervisor.options = {"redact_secrets": False}
        await served.ha_dev_manage_mcp_server(
            action="set_tool", tool="ha_restart", state="disabled"
        )
        settings_file = await _exported(served)
        settings_file["server_settings"]["features"] = {"redact_secrets": True}
        settings_file["server_settings"]["tools"] = {"tools": {}}
        supervisor.refusal = "expected a boolean for redact_secrets"
        replaced: list[str] = []
        real_replace = os.replace

        def only_the_first_replace(src: str, dst: str) -> None:
            if Path(dst).name == "tool_config.json":
                replaced.append(dst)
                if len(replaced) > 1:
                    raise OSError("disk full")
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", only_the_first_replace)
        with pytest.raises(
            ToolError, match=f"rollback_incomplete.*{supervisor.refusal}"
        ):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file=settings_file
            )

    async def test_a_failed_export_carries_the_supervisors_answer(
        self, supervisor: Supervisor, served: DevTools
    ) -> None:
        supervisor.info_refusal = "the app is not installed"
        with pytest.raises(ToolError, match=supervisor.info_refusal):
            await served.ha_dev_manage_mcp_server(action="export_settings")

    async def test_switching_the_policy_engine_needs_policy_access(
        self, supervisor: Supervisor, served: DevTools
    ) -> None:
        supervisor.options = {"enable_tool_security_policies": True}
        settings_file = await _exported(served)
        settings_file["server_settings"]["features"] = {
            "enable_tool_security_policies": False
        }

        with pytest.raises(ToolError, match="security-policy access is disabled"):
            await served.ha_dev_manage_mcp_server(
                action="import_settings", settings_file=settings_file
            )
        assert supervisor.saved == []


async def _exported(dev_tools: DevTools) -> dict[str, Any]:
    answer = await dev_tools.ha_dev_manage_mcp_server(action="export_settings")
    settings_file: dict[str, Any] = answer["data"]["settings_file"]
    return settings_file
