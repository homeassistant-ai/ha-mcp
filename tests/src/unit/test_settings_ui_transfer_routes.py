"""Settings export and import on a server's own settings page (#3099).

Standalone, Docker, the app (add-on) and the stdio sidecar serve these routes
themselves: they move the settings files, the File & YAML Tools permissions
through the component's services, and in the app the settings Supervisor
keeps as its options. The server's client talks to a real ``hass``.
"""

from __future__ import annotations

import asyncio
import errno
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.storage import Store

from ha_mcp.__main__ import OAuthProxyClient
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.tools import component_api, tools_filesystem
from ha_mcp.utils.config_write_lock import get_config_write_lock

from ._file_services import make_file_service
from ._settings_http_cases import EXPORT, IMPORT, _write
from ._settings_ui_app import (
    SELF_INFO,
    SELF_OPTIONS,
    app_server,
    in_app,
    post_settings,
    settings_http,
)
from ._settings_ui_app import settings_world as settings_world
from ._tools_addons_core import Supervisor, app_info
from ._tools_addons_core import supervisor as supervisor
from ._tools_addons_core import target_app as target_app


async def _export(
    monkeypatch: pytest.MonkeyPatch, client: HomeAssistantClient
) -> dict[str, Any]:
    response = await post_settings(monkeypatch, client, EXPORT, {})
    assert response.status_code == 200, response.text
    assert response.headers["content-disposition"].startswith("attachment;")
    bundle: dict[str, Any] = response.json()
    return bundle


async def test_standalone_settings_round_trip_without_connection_secrets(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    _write(settings_world, "tool_config.json", {"tools": {"ha_search": "disabled"}})
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    original = await _export(monkeypatch, core_client)
    assert original["contains_credentials"] is False
    # No File & YAML Tools entry: nothing to say about its permissions.
    assert original["entries"] == {}

    _write(settings_world, "tool_config.json", {"tools": {}})
    response = await post_settings(monkeypatch, core_client, IMPORT, original)

    assert response.json() == {
        "success": True,
        "restart_required": True,
        "restart": "server",
        "skipped": [],
    }
    assert await _export(monkeypatch, core_client) == original


async def test_an_embedded_servers_file_keeps_this_servers_connection(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    bundle = await _export(monkeypatch, core_client)
    bundle["contains_credentials"] = True
    bundle["entries"]["server"] = {"data": {"webhook_id": "x"}, "options": {}}
    bundle["server_settings"]["backup"] = {"auto_backup_retain_per_entity": 21}

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert response.json()["skipped"] == ["connection"]
    assert json.loads((settings_world / "backup_settings.json").read_text()) == {
        "auto_backup_retain_per_entity": 21
    }
    # Nothing of the connection lands on this server.
    names = await asyncio.to_thread(os.listdir, settings_world)
    assert {n for n in names if not n.startswith(".")} == {"backup_settings.json"}


async def test_file_permissions_move_through_the_tools_entry(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    assert bundle["entries"]["tools"] == {
        "allowed_dirs": ["pyscript"],
        "extra_yaml_keys": [],
    }
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": ["mqtt"]}

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert response.json()["skipped"] == []
    assert (await _export(monkeypatch, core_client))["entries"]["tools"] == {
        "allowed_dirs": ["www"],
        "extra_yaml_keys": ["mqtt"],
    }


async def test_a_refused_directory_leaves_the_permissions_as_they_were(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    original = await _export(monkeypatch, core_client)
    bundle = json.loads(json.dumps(original))
    bundle["entries"]["tools"]["allowed_dirs"] = ["www", "../outside"]

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()["error"]) == (400, "invalid_backup")
    assert await _export(monkeypatch, core_client) == original


async def test_a_failed_permission_write_restores_files_and_permissions(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    original = await _export(monkeypatch, core_client)
    bundle = json.loads(json.dumps(original))
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": ["mqtt"]}
    bundle["server_settings"]["features"] = {"redact_secrets": True}
    save = Store.async_save

    async def fail_keys(store: Store, data: Any) -> None:
        if data == {"keys": ["mqtt"]}:
            raise OSError("storage unavailable")
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", fail_keys)
    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()["error"]) == (500, "restore_failed")
    assert "tools store unavailable" in response.json()["detail"]
    monkeypatch.setattr(Store, "async_save", save)
    assert await _export(monkeypatch, core_client) == original


async def test_one_failed_permission_undo_still_undoes_the_other(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    # "http" is refused after "mqtt" is saved, so the import fails and undoes both.
    bundle["entries"]["tools"] = {
        "allowed_dirs": ["www"],
        "extra_yaml_keys": ["mqtt", "http"],
    }
    save = Store.async_save

    async def fail_paths_undo(store: Store, data: Any) -> None:
        if data == {"paths": ["pyscript"]}:
            raise OSError("storage unavailable")
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", fail_paths_undo)
    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()["error"]) == (
        400,
        "rollback_incomplete",
    )
    monkeypatch.setattr(Store, "async_save", save)
    assert (await _export(monkeypatch, core_client))["entries"]["tools"] == {
        "allowed_dirs": ["www"],
        "extra_yaml_keys": [],
    }


async def test_permissions_without_a_tools_entry_are_reported_as_skipped(
    monkeypatch: pytest.MonkeyPatch, core_client: HomeAssistantClient
) -> None:
    bundle = await _export(monkeypatch, core_client)
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": []}

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert response.status_code == 200
    assert response.json()["skipped"] == ["file_permissions"]


@pytest.mark.parametrize(
    ("change", "status", "code"),
    [
        ({"version": 2, "new_section": {}}, 400, "incompatible_version"),
        ({"format": "other"}, 400, "invalid_backup"),
        ({"contains_credentials": True}, 400, "invalid_backup"),
        ({"server_settings": {"tools": "no"}}, 400, "invalid_backup"),
    ],
)
async def test_an_unusable_file_changes_nothing(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    change: dict[str, Any],
    status: int,
    code: str,
) -> None:
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    original = await _export(monkeypatch, core_client)

    response = await post_settings(
        monkeypatch, core_client, IMPORT, {**original, **change}
    )

    assert (response.status_code, response.json()["error"]) == (status, code)
    assert await _export(monkeypatch, core_client) == original


async def test_an_oversized_upload_is_refused_while_it_is_read(
    monkeypatch: pytest.MonkeyPatch, core_client: HomeAssistantClient
) -> None:
    chunk = b"x" * (1024 * 1024)
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(64):
            sent += len(chunk)
            yield chunk

    async with settings_http(app_server(monkeypatch, core_client)) as http:
        response = await http.post(
            IMPORT, content=body(), headers={"Content-Type": "application/json"}
        )

    assert (response.status_code, response.json()["error"]) == (413, "too_large")
    # Stops reading just past the limit instead of holding all 64 MiB.
    assert sent <= 6 * len(chunk)


async def test_standalone_server_imports_settings_exported_from_local_stdio(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    hass_access_token: str,
) -> None:
    # The sidecar reaches Home Assistant with the URL and token it inherits.
    monkeypatch.setenv("HOMEASSISTANT_URL", core_client.base_url)
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", hass_access_token)
    reset_global_settings()
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    async with settings_http(None, is_sidecar=True) as http:
        exported = (await http.post(EXPORT, json={})).json()

    _write(settings_world, "feature_flags.json", {"redact_secrets": False})
    response = await post_settings(monkeypatch, core_client, IMPORT, exported)

    assert response.json()["restart_required"] is True
    assert json.loads((settings_world / "feature_flags.json").read_text()) == {
        "redact_secrets": True
    }


async def test_importing_only_the_policy_switch_asks_for_no_restart(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    """The running server reads the switch on every call."""
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    bundle = await _export(monkeypatch, core_client)
    bundle["server_settings"]["features"]["enable_tool_security_policies"] = True

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert response.json()["restart_required"] is False
    assert get_global_settings().enable_tool_security_policies is True


class TestInsideTheApp:
    @pytest.fixture
    def app(
        self, monkeypatch: pytest.MonkeyPatch, supervisor: Supervisor
    ) -> Supervisor:
        in_app(monkeypatch, supervisor)
        supervisor.answer(
            *SELF_INFO,
            app_info(
                options={"enable_tool_search": True, "auto_backup_retain_per_entity": 9}
            ),
        )
        return supervisor

    async def test_export_carries_the_settings_kept_as_app_options(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        bundle = await _export(monkeypatch, core_client)

        assert bundle["server_settings"]["features"] == {"enable_tool_search": True}
        assert bundle["server_settings"]["backup"] == {
            "auto_backup_retain_per_entity": 9
        }

    async def test_importing_only_the_policy_switch_asks_for_no_restart(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """The export also names every other app option, unchanged."""
        options = {"enable_tool_search": True, "enable_tool_security_policies": False}
        app.answer(*SELF_INFO, app_info(options=options))
        app.answer(*SELF_OPTIONS)
        bundle = await _export(monkeypatch, core_client)
        bundle["server_settings"]["features"]["enable_tool_security_policies"] = True

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert response.json()["restart_required"] is False

    async def test_an_import_applies_a_policy_switch_saved_elsewhere(
        self,
        supervisor: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """The file and the saved option agree; only the running app is behind."""
        in_app(monkeypatch, supervisor)
        supervisor.answer(
            *SELF_INFO, app_info(options={"enable_tool_security_policies": True})
        )
        bundle = await _export(monkeypatch, core_client)
        monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", "false")
        reset_global_settings()

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert response.json()["restart_required"] is False
        assert get_global_settings().enable_tool_security_policies is True

    async def test_a_flag_this_app_has_no_option_for_still_asks_for_the_restart(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """The app reads such a flag from the file, at its next start."""
        bundle = await _export(monkeypatch, core_client)
        bundle["server_settings"]["features"]["enable_code_mode"] = True

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert response.json()["restart_required"] is True
        assert app.sent(*SELF_OPTIONS) == []

    async def test_import_writes_the_app_options_it_changes(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        app.answer(*SELF_OPTIONS)
        bundle = await _export(monkeypatch, core_client)
        bundle["server_settings"]["backup"] = {"auto_backup_retain_per_entity": 30}

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert response.json()["restart_required"] is True
        [sent] = app.sent(*SELF_OPTIONS)
        assert sent["options"] == {
            "enable_tool_search": True,
            "auto_backup_retain_per_entity": 30,
        }

    async def test_an_import_that_cannot_save_the_rules_keeps_the_app_options(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
    ) -> None:
        """On a full disk it reported a failure and left the policies off."""
        app.answer(*SELF_OPTIONS)
        monkeypatch.setenv("ENABLE_TOOL_SECURITY_POLICIES", "true")
        reset_global_settings()
        bundle = await _export(monkeypatch, core_client)
        bundle["server_settings"]["features"] = {"enable_tool_search": False}
        bundle["server_settings"]["policy"] = {"wait_seconds": 12}
        replace = os.replace

        def disk_full(source: Any, target: Any) -> None:
            if Path(target).name == "tool_policy.json":
                raise OSError(errno.ENOSPC, "No space left on device")
            replace(source, target)

        monkeypatch.setattr(os, "replace", disk_full)
        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert (response.status_code, response.json()["error"]) == (
            500,
            "restore_failed",
        )
        assert app.sent(*SELF_OPTIONS) == []

    async def test_supervisor_refusing_the_options_restores_the_files(
        self,
        app: Supervisor,
        monkeypatch: pytest.MonkeyPatch,
        core_client: HomeAssistantClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        app.refuse(*SELF_OPTIONS, "unknown option")
        original = await _export(monkeypatch, core_client)
        bundle = json.loads(json.dumps(original))
        bundle["server_settings"]["backup"] = {"auto_backup_retain_per_entity": 30}
        bundle["server_settings"]["policy"] = {"wait_seconds": 12}

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert (response.status_code, response.json()["error"]) == (
            500,
            "restore_failed",
        )
        assert "unknown option" in response.json()["detail"]
        assert "unknown option" in caplog.text
        assert await _export(monkeypatch, core_client) == original


class TestAnUnreadableAppConfiguration:
    """Supervisor cannot report the app's options."""

    async def test_export_fails_instead_of_leaving_the_app_options_out(
        self,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        in_app(monkeypatch, supervisor)
        supervisor.refuse(*SELF_INFO, "unavailable", status=503)

        response = await post_settings(monkeypatch, core_client, EXPORT, {})

        assert (response.status_code, response.json()["error"]) == (
            500,
            "export_failed",
        )
        assert "unavailable" in response.json()["detail"]
        assert "unavailable" in caplog.text

    async def test_import_fails_and_restores_the_files(
        self,
        settings_world: Path,
        monkeypatch: pytest.MonkeyPatch,
        supervisor: Supervisor,
        core_client: HomeAssistantClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        bundle = await _export(monkeypatch, core_client)
        bundle["server_settings"]["backup"] = {"auto_backup_retain_per_entity": 30}
        in_app(monkeypatch, supervisor)
        supervisor.refuse(*SELF_INFO, "unavailable", status=503)

        response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

        assert (response.status_code, response.json()["error"]) == (
            500,
            "restore_failed",
        )
        assert "unavailable" in response.json()["detail"]
        assert "unavailable" in caplog.text
        assert not (settings_world / "backup_settings.json").exists()
        assert supervisor.sent(*SELF_OPTIONS) == []


async def test_an_undo_keeps_a_permission_saved_during_the_import(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    administrator = await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    # "http" is refused, so the import fails after both writes and undoes them.
    bundle["entries"]["tools"] = {
        "allowed_dirs": ["www"],
        "extra_yaml_keys": ["mqtt", "http"],
    }
    save = Store.async_save
    saves: list[asyncio.Future[Any]] = []

    async def another_save_in_between(store: Store, data: Any) -> None:
        await save(store, data)
        if data == {"paths": ["www"]}:
            # Another administrator saves the directories right after the import.
            saves.append(
                asyncio.ensure_future(
                    administrator("set_allowed_paths", {"paths": ["media"]})
                )
            )
        elif data == {"keys": ["mqtt"]}:
            await saves[0]

    monkeypatch.setattr(Store, "async_save", another_save_in_between)
    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()["error"]) == (400, "invalid_backup")
    monkeypatch.setattr(Store, "async_save", save)
    assert (await _export(monkeypatch, core_client))["entries"]["tools"] == {
        "allowed_dirs": ["media"],
        "extra_yaml_keys": [],
    }


def _on_service_call(hass: HomeAssistant, service: str) -> asyncio.Event:
    """Set when Home Assistant receives a call to ``ha_mcp_tools.<service>``."""
    called = asyncio.Event()

    @callback
    def seen(event: Event[Any]) -> None:
        if (
            event.data.get("domain") == "ha_mcp_tools"
            and event.data.get("service") == service
        ):
            called.set()

    hass.bus.async_listen(EVENT_CALL_SERVICE, seen)
    return called


async def test_a_lost_permission_reply_that_cannot_be_undone_is_reported(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    hass_access_token: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    # The component stores ["www"] for this list.
    bundle["entries"]["tools"] = {
        "allowed_dirs": ["www", "../outside"],
        "extra_yaml_keys": [],
    }
    impatient = HomeAssistantClient(
        base_url=core_client.base_url,
        token=hass_access_token,
        verify_ssl=False,
        timeout=2,
    )
    save = Store.async_save
    calls: list[asyncio.Event] = []

    async def save_once_the_reply_is_lost(store: Store, data: Any) -> None:
        if data == {"paths": ["www"]}:
            # Held until the import's undo arrives, so the first reply times out
            # and Core stores the list only then.
            calls.append(_on_service_call(hass, "set_allowed_paths"))
            await asyncio.wait_for(calls[0].wait(), 30)
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", save_once_the_reply_is_lost)
    try:
        response = await post_settings(monkeypatch, impatient, IMPORT, bundle)
    finally:
        await impatient.close()

    # The undo got a reply and kept the value (an undo that failed logs differently).
    assert "could not undo allowed_dirs: its write got no reply" in caplog.text
    assert (response.status_code, response.json()["error"]) == (
        500,
        "rollback_incomplete",
    )
    assert "Command timeout" in response.json()["detail"]


async def test_an_export_waits_for_an_import_in_progress(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    original = await _export(monkeypatch, core_client)
    bundle = json.loads(json.dumps(original))
    bundle["server_settings"]["features"] = {"redact_secrets": True}
    # "http" is refused, so the import fails and rolls back.
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": ["http"]}
    paused, release = asyncio.Event(), asyncio.Event()
    save = Store.async_save

    async def pause_the_import(store: Store, data: Any) -> None:
        await save(store, data)
        if data == {"paths": ["www"]}:
            paused.set()
            await release.wait()

    monkeypatch.setattr(Store, "async_save", pause_the_import)
    importing = asyncio.create_task(
        post_settings(monkeypatch, core_client, IMPORT, bundle)
    )
    try:
        await paused.wait()
        lock = get_config_write_lock()
        acquire, waiting = lock.acquire, asyncio.Event()

        async def note_the_wait() -> bool:
            waiting.set()
            return await acquire()

        monkeypatch.setattr(lock, "acquire", note_the_wait)
        exporting = asyncio.create_task(_export(monkeypatch, core_client))
        waited = asyncio.create_task(waiting.wait())
        # Either the export queues behind the import or it reads mid-import.
        await asyncio.wait({exporting, waited}, return_when=asyncio.FIRST_COMPLETED)
        waited.cancel()
    finally:
        release.set()
    await importing

    assert await exporting == original


async def test_a_permission_saved_after_the_import_read_it_stops_the_import(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    administrator = await make_file_service(hass, allowed="pyscript")
    original = await _export(monkeypatch, core_client)
    bundle = json.loads(json.dumps(original))
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": []}
    save = Store.async_save
    holding, release = asyncio.Event(), asyncio.Event()

    async def hold_the_administrators_save(store: Store, data: Any) -> None:
        if data == {"paths": ["media"]}:
            # Until it is stored, the directories still read ["pyscript"].
            holding.set()
            await release.wait()
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", hold_the_administrators_save)
    saving = asyncio.ensure_future(
        administrator("set_allowed_paths", {"paths": ["media"]})
    )
    await holding.wait()
    # Called after both reads; it compares once the administrator's save is done.
    written = _on_service_call(hass, "set_allowed_paths")
    importing = asyncio.ensure_future(
        post_settings(monkeypatch, core_client, IMPORT, bundle)
    )
    await written.wait()
    release.set()
    await saving
    response = await importing

    assert (response.status_code, response.json()["error"]) == (
        409,
        "permissions_changed",
    )
    assert (await _export(monkeypatch, core_client))["entries"]["tools"] == {
        "allowed_dirs": ["media"],
        "extra_yaml_keys": [],
    }


async def test_a_restore_the_component_rejects_is_an_incomplete_rollback(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    config = Path(hass.config.config_dir)
    outside = config.parent / "outside_config"
    await asyncio.to_thread((config / "shared").mkdir)
    await asyncio.to_thread(outside.mkdir)
    await make_file_service(hass, allowed="shared")
    bundle = await _export(monkeypatch, core_client)
    # "http" is refused, so the import fails and undoes the directories.
    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": ["http"]}
    save = Store.async_save

    def point_outside() -> None:
        (config / "shared").rmdir()
        (config / "shared").symlink_to(outside, target_is_directory=True)

    async def move_the_directory(store: Store, data: Any) -> None:
        await save(store, data)
        if data == {"paths": ["www"]}:
            # "shared" now leads outside the config directory.
            await asyncio.to_thread(point_outside)

    monkeypatch.setattr(Store, "async_save", move_the_directory)
    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()["error"]) == (
        400,
        "rollback_incomplete",
    )


async def test_an_export_that_cannot_read_the_permissions_fails(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    # Home Assistant is restarting: the permission read gets no answer.
    monkeypatch.setattr(
        core_client,
        "get_services",
        AsyncMock(side_effect=HomeAssistantConnectionError("restarting")),
    )

    response = await post_settings(monkeypatch, core_client, EXPORT, {})

    assert (response.status_code, response.json()) == (
        503,
        {"success": False, "error": "export_failed", "detail": "restarting"},
    )


async def test_an_import_that_cannot_read_the_permissions_says_why(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    monkeypatch.setattr(
        core_client,
        "get_services",
        AsyncMock(side_effect=HomeAssistantConnectionError("restarting")),
    )

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()) == (
        503,
        {"success": False, "error": "restore_failed", "detail": "restarting"},
    )


async def test_a_component_older_than_the_server_is_named_as_the_reason(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    released = tools_filesystem.SERVER_VERSION
    ahead = f"{int(released.split('.')[0]) + 1}.0.0"
    monkeypatch.setattr(tools_filesystem, "SERVER_VERSION", ahead)
    monkeypatch.setattr(component_api, "SERVER_VERSION", ahead)

    response = await post_settings(monkeypatch, core_client, EXPORT, {})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert released in detail and ahead in detail
    assert "{" not in detail


@pytest.mark.parametrize(
    ("writes_left", "code"), [(0, "restore_failed"), (1, "rollback_incomplete")]
)
async def test_a_full_disk_is_named_as_the_reason(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    writes_left: int,
    code: str,
) -> None:
    _write(settings_world, "tool_config.json", {"tools": {"ha_search": "disabled"}})
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    bundle = await _export(monkeypatch, core_client)
    bundle["server_settings"]["tools"] = {"tools": {}}
    bundle["server_settings"]["features"] = {"redact_secrets": False}
    replace = os.replace
    left = iter(range(writes_left))

    def replace_until_full(src: Any, dest: Any) -> None:
        if next(left, None) is None:
            raise OSError(errno.ENOSPC, "No space left on device", str(dest))
        replace(src, dest)

    monkeypatch.setattr(os, "replace", replace_until_full)

    response = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (response.status_code, response.json()) == (
        500,
        {"success": False, "error": code, "detail": "No space left on device"},
    )


async def test_an_export_over_the_import_limit_is_refused(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    denied = [f"sensor.test_{i:06d}" for i in range(200_000)]
    _write(settings_world, "entity_visibility.json", {"deny_entity_ids": denied})

    response = await post_settings(monkeypatch, core_client, EXPORT, {})

    assert response.status_code == 413
    assert response.json() == {"success": False, "error": "too_large"}


async def test_oauth_modes_settings_page_moves_settings_without_permissions(
    hass: HomeAssistant,
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    # The page is no MCP call, so no user's Home Assistant token comes with it.
    proxy = cast(HomeAssistantClient, OAuthProxyClient(core_client.base_url))
    exported = await post_settings(monkeypatch, proxy, EXPORT, {})
    bundle = exported.json()
    assert exported.headers["x-ha-mcp-skipped"] == "file_permissions_unreachable"
    assert bundle["entries"] == {}
    assert bundle["server_settings"]["features"] == {"redact_secrets": True}

    bundle["entries"]["tools"] = {"allowed_dirs": ["www"], "extra_yaml_keys": []}
    bundle["server_settings"]["features"] = {"redact_secrets": False}
    response = await post_settings(monkeypatch, proxy, IMPORT, bundle)

    assert response.json()["skipped"] == ["file_permissions_unreachable"]
    assert json.loads((settings_world / "feature_flags.json").read_text()) == {
        "redact_secrets": False
    }
    assert (await _export(monkeypatch, core_client))["entries"]["tools"] == {
        "allowed_dirs": ["pyscript"],
        "extra_yaml_keys": [],
    }


async def test_an_import_replaces_the_policy_only_after_the_permissions(
    hass: HomeAssistant,
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
) -> None:
    await make_file_service(hass, allowed="pyscript")
    bundle = await _export(monkeypatch, core_client)
    rules = [{"tool_name": "ha_call_service", "when": []}]
    bundle["server_settings"]["policy"] = {"rules": rules}
    bundle["server_settings"]["visibility"] = {"deny_entity_ids": ["sun.sun"]}
    # The component refuses "../outside", so this import fails and rolls back.
    bundle["entries"]["tools"] = {
        "allowed_dirs": ["www", "../outside"],
        "extra_yaml_keys": [],
    }
    gates = [
        settings_world / "tool_policy.json",
        settings_world / "entity_visibility.json",
    ]
    save = Store.async_save
    seen: list[list[bool]] = []

    async def note_the_gates(store: Store, data: Any) -> None:
        if "paths" in data:
            seen.append([await asyncio.to_thread(gate.exists) for gate in gates])
        await save(store, data)

    monkeypatch.setattr(Store, "async_save", note_the_gates)
    failed = await post_settings(monkeypatch, core_client, IMPORT, bundle)
    bundle["entries"]["tools"]["allowed_dirs"] = ["www"]
    imported = await post_settings(monkeypatch, core_client, IMPORT, bundle)

    assert (failed.status_code, failed.json()["error"]) == (400, "invalid_backup")
    assert imported.json()["success"] is True
    # Every permission write ran under this server's own policy and visibility.
    assert seen and all(state == [False, False] for state in seen)
    assert [gate.exists() for gate in gates] == [True, True]
