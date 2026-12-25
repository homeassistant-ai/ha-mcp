"""The settings page inside the app, where the app's options are the settings.

Supervisor replaces an app's options in full on every write, so a save reads
the current options and writes them back with the change merged in; the GET
handlers show the saved options, not the values the app started with. A save
asks for a restart and never restarts the app itself. The handlers ask the
stand-in Supervisor of ``_tools_addons_core`` directly, as the app does.
"""

from __future__ import annotations

from typing import Any

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings

from ._core_client import refused_url
from ._settings_http_cases import FEATURES, PATHS
from ._settings_ui_app import (
    APP_TOKEN,
    SELF_INFO,
    SELF_OPTIONS,
    app_server,
    ha_mcp_tasks,
    in_app,
    post_settings,
    settings_http,
    with_env,
)
from ._settings_ui_app import settings_world as settings_world
from ._tools_addons_core import Supervisor, app_info
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app

BACKUP_CONFIG = "/api/settings/backup-config"
ADVANCED = "/api/settings/advanced"
STORED = {
    "ha_tool_concurrency": 4,
    "enable_tool_search": False,
    "verify_ssl": True,
    "auto_backup_throttle_minutes": 0,
    "auto_backup_retain_per_entity": 100,
    "enable_auto_backup": True,
}


def _saved(
    monkeypatch: pytest.MonkeyPatch, supervisor: Supervisor, options: dict[str, Any]
) -> None:
    """Inside the app, whose saved options are ``options``."""
    in_app(monkeypatch, supervisor)
    supervisor.answer(*SELF_INFO, app_info(options=options))


@pytest.fixture
def app(monkeypatch: pytest.MonkeyPatch, supervisor: Supervisor) -> Supervisor:
    """Inside the app, with ``STORED`` as its saved options."""
    _saved(monkeypatch, supervisor, STORED)
    return supervisor


async def _get(
    monkeypatch: pytest.MonkeyPatch, client: HomeAssistantClient, path: str
) -> dict[str, Any]:
    async with settings_http(app_server(monkeypatch, client)) as http:
        response = await http.get(path)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _written(app: Supervisor) -> dict[str, Any]:
    [body] = app.sent(*SELF_OPTIONS)
    options: dict[str, Any] = body["options"]
    return options


def _advanced_row(body: dict[str, Any], field: str) -> dict[str, Any]:
    row: dict[str, Any] = next(f for f in body["fields"] if f["field"] == field)
    return row


@pytest.mark.parametrize(
    ("beta", "tools", "reason"),
    [
        (True, True, "need a restart"),
        (True, False, "are disabled"),
        (False, True, "are disabled"),
    ],
)
async def test_file_tools_switched_on_ask_for_the_restart_they_need(
    beta: bool,
    tools: bool,
    reason: str,
    monkeypatch: pytest.MonkeyPatch,
    supervisor: Supervisor,
    core_client: HomeAssistantClient,
) -> None:
    """The app started with the tools off and reads its options only at a start."""
    with_env(
        monkeypatch, ENABLE_BETA_FEATURES="true", HAMCP_ENABLE_FILESYSTEM_TOOLS="false"
    )
    options = {"enable_beta_features": beta, "enable_filesystem_tools": tools}
    _saved(monkeypatch, supervisor, options)

    body = await _get(monkeypatch, core_client, PATHS)

    assert body["available"] is False
    assert body["load_failed"] is False
    assert reason in body["reason"]


async def test_file_tools_are_not_called_off_when_the_saved_options_are_unknown(
    monkeypatch: pytest.MonkeyPatch,
    supervisor: Supervisor,
    core_client: HomeAssistantClient,
) -> None:
    """The app started with the tools off; they may be switched on by now."""
    with_env(
        monkeypatch, ENABLE_BETA_FEATURES="true", HAMCP_ENABLE_FILESYSTEM_TOOLS="false"
    )
    in_app(monkeypatch, supervisor)
    supervisor.reply(*SELF_INFO, status=503, text="Supervisor busy")

    body = await _get(monkeypatch, core_client, PATHS)

    assert body["available"] is False
    assert body["load_failed"] is True
    assert "saved values could not be read" in body["reason"]


class TestBackupConfigSave:
    async def test_a_save_keeps_every_other_option_and_leaves_the_restart_to_the_user(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """The page's Restart button is the one restart; a restart fired from
        the save would race the answer and show "Restart failed"."""
        app.answer(*SELF_OPTIONS)
        tasks_before = ha_mcp_tasks()

        response = await post_settings(
            monkeypatch,
            core_client,
            BACKUP_CONFIG,
            {"enable_auto_backup": False, "auto_backup_throttle_minutes": 5},
        )

        body = response.json()
        assert response.status_code == 200
        assert body["mode"] == "addon"
        assert body["restart_required"] is True
        assert "restarting" not in body
        assert _written(app) == {
            **STORED,
            "enable_auto_backup": False,
            "auto_backup_throttle_minutes": 5,
        }
        assert app.requests == [SELF_INFO, SELF_OPTIONS]
        assert ha_mcp_tasks() - tasks_before == set()

    async def test_supervisor_refusing_the_options_is_a_validation_failure(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """Supervisor's own status and reason reach the page, not a generic 502."""
        app.refuse(*SELF_OPTIONS, "value must be at most 32 for ha_tool_concurrency")

        response = await post_settings(
            monkeypatch, core_client, BACKUP_CONFIG, {"enable_auto_backup": True}
        )

        assert response.status_code == 400
        error = response.json()["error"]
        assert error["code"] == "CONFIG_VALIDATION_FAILED"
        assert "ha_tool_concurrency" in error["message"]

    async def test_a_dropped_options_write_is_a_connection_failure(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.drop(*SELF_OPTIONS)

        response = await post_settings(
            monkeypatch, core_client, BACKUP_CONFIG, {"enable_auto_backup": True}
        )

        assert response.status_code == 502
        assert response.json()["error"]["code"] == "CONNECTION_FAILED"

    async def test_supervisor_failing_the_options_read_writes_nothing(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        """No body was sent, so it is no schema problem: a connection failure."""
        in_app(monkeypatch, supervisor)
        supervisor.reply(*SELF_INFO, status=503, text="Supervisor busy")

        response = await post_settings(
            monkeypatch, core_client, BACKUP_CONFIG, {"enable_auto_backup": True}
        )

        assert response.status_code == 502
        error = response.json()["error"]
        assert error["code"] == "CONNECTION_FAILED"
        assert "503" in error["message"]
        assert supervisor.requests == [SELF_INFO]

    async def test_an_unreachable_supervisor_is_a_connection_failure(
        self,
        monkeypatch: pytest.MonkeyPatch,
        socket_enabled: None,
        core_client: HomeAssistantClient,
    ) -> None:
        monkeypatch.setenv("SUPERVISOR_TOKEN", APP_TOKEN)
        monkeypatch.setenv("SUPERVISOR_BASE_URL", refused_url())

        response = await post_settings(
            monkeypatch, core_client, BACKUP_CONFIG, {"enable_auto_backup": True}
        )

        assert response.status_code == 502
        assert response.json()["error"]["code"] == "CONNECTION_FAILED"


class TestFeatureFlagSave:
    async def test_a_save_merges_the_flag_and_leaves_the_restart_to_the_user(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.answer(*SELF_OPTIONS)
        tasks_before = ha_mcp_tasks()

        response = await post_settings(
            monkeypatch, core_client, FEATURES, {"flags": {"enable_tool_search": True}}
        )

        body = response.json()
        assert response.status_code == 200
        assert body["mode"] == "addon"
        assert body["restart_required"] is True
        assert _written(app) == {**STORED, "enable_tool_search": True}
        assert ha_mcp_tasks() - tasks_before == set()

    @pytest.mark.parametrize("switched_on", [True, False])
    async def test_the_policy_switch_reaches_the_running_app(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
        switched_on: bool,
    ) -> None:
        """The app reads its options only at start, so without this the switch
        would read as saved while the running app kept the old value."""
        app.answer(*SELF_OPTIONS)
        with_env(monkeypatch, ENABLE_TOOL_SECURITY_POLICIES=str(not switched_on))

        response = await post_settings(
            monkeypatch,
            core_client,
            FEATURES,
            {"flags": {"enable_tool_security_policies": switched_on}},
        )

        assert response.json()["restart_required"] is False
        assert _written(app)["enable_tool_security_policies"] is switched_on
        assert get_global_settings().enable_tool_security_policies is switched_on

    async def test_a_policy_switch_supervisor_refuses_stays_as_it_was(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.refuse(*SELF_OPTIONS, "unknown option")
        with_env(monkeypatch, ENABLE_TOOL_SECURITY_POLICIES="true")

        await post_settings(
            monkeypatch,
            core_client,
            FEATURES,
            {"flags": {"enable_tool_security_policies": False}},
        )

        assert get_global_settings().enable_tool_security_policies is True

    async def test_a_switch_saved_elsewhere_reaches_the_running_app(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        """The page shows the saved option, from the Configuration page or a
        save whose answer was lost, so the running app has to follow it."""
        _saved(
            monkeypatch, supervisor, {**STORED, "enable_tool_security_policies": True}
        )
        with_env(monkeypatch, ENABLE_TOOL_SECURITY_POLICIES="false")

        await _get(monkeypatch, core_client, FEATURES)

        assert get_global_settings().enable_tool_security_policies is True

    async def test_supervisor_refusing_the_flag_is_a_validation_failure(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.refuse(*SELF_OPTIONS, "unknown option")

        response = await post_settings(
            monkeypatch, core_client, FEATURES, {"flags": {"enable_tool_search": True}}
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "CONFIG_VALIDATION_FAILED"

    async def test_turning_beta_back_on_keeps_the_beta_features_saved_under_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        """Turning the master off kept the sub-flags; turning it on restores them."""
        stored = {
            "enable_beta_features": False,
            "enable_yaml_config_editing": True,
            "enable_filesystem_tools": True,
            "verify_ssl": True,
        }
        _saved(monkeypatch, supervisor, stored)
        supervisor.answer(*SELF_OPTIONS)
        # The dev app writes the master's variable from its options.
        with_env(monkeypatch, ENABLE_BETA_FEATURES="false")

        response = await post_settings(
            monkeypatch,
            core_client,
            FEATURES,
            {"flags": {"enable_beta_features": True}},
        )

        assert response.status_code == 200, response.json()
        assert _written(supervisor) == {**stored, "enable_beta_features": True}


class TestAdvancedSave:
    async def test_an_app_synced_field_is_saved_to_supervisor(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """The page promises the app's Configuration tab and itself stay in step."""
        app.answer(*SELF_OPTIONS)
        with_env(monkeypatch, HA_TOOL_CONCURRENCY="0", HA_VERIFY_SSL="true")

        response = await post_settings(
            monkeypatch, core_client, ADVANCED, {"ha_tool_concurrency": 8}
        )

        body = response.json()
        assert response.status_code == 200, body
        assert body["mode"] == "addon"
        assert body["applied"] == {"ha_tool_concurrency": 8}
        assert body["restart_required"] is True
        assert _written(app) == {**STORED, "ha_tool_concurrency": 8}

    async def test_supervisor_refusing_the_field_is_a_validation_failure(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.refuse(*SELF_OPTIONS, "bad value")
        with_env(monkeypatch, HA_TOOL_CONCURRENCY="0")

        response = await post_settings(
            monkeypatch, core_client, ADVANCED, {"ha_tool_concurrency": 8}
        )

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "CONFIG_VALIDATION_FAILED"


class TestSavedOptionsShown:
    """Editing the app's Configuration tab or the page without a restart must
    not leave the page showing the values the app started with."""

    async def test_a_flag_shows_its_saved_option(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        _saved(monkeypatch, supervisor, {"enable_tool_search": True})
        with_env(monkeypatch, ENABLE_TOOL_SEARCH="false")

        row = (await _get(monkeypatch, core_client, FEATURES))["flags"][
            "enable_tool_search"
        ]

        assert row["value"] is True
        assert row["origin"] == "addon"

    async def test_an_app_synced_advanced_field_shows_its_saved_option(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        _saved(monkeypatch, supervisor, {"ha_tool_concurrency": 4, "verify_ssl": False})
        with_env(monkeypatch, HA_TOOL_CONCURRENCY="8", HA_VERIFY_SSL="true")

        body = await _get(monkeypatch, core_client, ADVANCED)

        concurrency = _advanced_row(body, "ha_tool_concurrency")
        assert concurrency["value"] == 4
        assert concurrency["origin"] == "addon"
        assert concurrency["editable"] is True
        assert _advanced_row(body, "verify_ssl")["value"] is False

    async def test_an_advanced_field_shows_its_start_value_when_supervisor_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        in_app(monkeypatch, supervisor)
        supervisor.reply(*SELF_INFO, status=503, text="Supervisor busy")
        with_env(monkeypatch, HA_TOOL_CONCURRENCY="8")

        body = await _get(monkeypatch, core_client, ADVANCED)

        assert _advanced_row(body, "ha_tool_concurrency")["value"] == 8

    async def test_a_flag_shows_its_start_value_when_supervisor_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        in_app(monkeypatch, supervisor)
        supervisor.reply(*SELF_INFO, status=503, text="Supervisor busy")
        with_env(monkeypatch, ENABLE_TOOL_SEARCH="false")

        row = (await _get(monkeypatch, core_client, FEATURES))["flags"][
            "enable_tool_search"
        ]

        assert row["value"] is False
        assert row["origin"] == "addon"

    async def test_an_advanced_field_supervisor_does_not_manage_ignores_the_options(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        _saved(monkeypatch, supervisor, {"fuzzy_threshold": 99})

        row = _advanced_row(
            await _get(monkeypatch, core_client, ADVANCED), "fuzzy_threshold"
        )

        assert row["origin"] == "default"
        assert row["value"] == get_global_settings().fuzzy_threshold != 99

    async def test_a_flag_saved_before_the_restart_shows_the_saved_value(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        """Codex P2: saved in the Configuration tab but not restarted yet, the
        master has no variable at this boot, so its origin is the default."""
        _saved(monkeypatch, supervisor, {"enable_beta_features": True})

        row = (await _get(monkeypatch, core_client, FEATURES))["flags"][
            "enable_beta_features"
        ]

        assert row["origin"] == "default"
        assert row["value"] is True

    async def test_outside_the_app_supervisor_is_not_asked(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
    ) -> None:
        monkeypatch.setenv("SUPERVISOR_BASE_URL", f"http://{supervisor.url}")

        await _get(monkeypatch, core_client, FEATURES)

        assert supervisor.requests == []
