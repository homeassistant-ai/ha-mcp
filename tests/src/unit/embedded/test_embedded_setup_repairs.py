"""The repair issues the server entry's bring-up files on failure (#2427).

Runs on a real ``hass`` with a real server config entry and the real issue
registry; only the in-process server's start and stop and the webhook / LLM API
registration (this component's own collaborators) are replaced.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.models import TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockUser

from custom_components.ha_mcp_tools import bundled_server, embedded_server
from custom_components.ha_mcp_tools import embedded_setup as esetup
from custom_components.ha_mcp_tools.const import (
    DATA_MANAGER,
    DATA_REFRESH_TOKEN_ID,
    DATA_SERVER_USER_ID,
    DOMAIN,
    ISSUE_PACKAGE_FAILED,
    ISSUE_RESTART_NEEDED,
    ISSUE_START_FAILED,
)

from .._embedded_server_core import new_manager
from .._server_entry import add_server_entry


class _Collaborators:
    """The replaced collaborators a bring-up test asserts on."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.start = AsyncMock()
        self.stop = AsyncMock()
        self.register_webhook = AsyncMock(return_value=False)
        self.register_llm_api = AsyncMock()
        monkeypatch.setattr(esetup.EmbeddedServerManager, "async_start", self.start)
        monkeypatch.setattr(esetup.EmbeddedServerManager, "async_stop", self.stop)
        monkeypatch.setattr(esetup, "async_register_webhook", self.register_webhook)
        monkeypatch.setattr(esetup, "async_register_llm_api", self.register_llm_api)


@pytest.fixture
def collaborators(monkeypatch: pytest.MonkeyPatch) -> _Collaborators:
    return _Collaborators(monkeypatch)


class TestBringUpRepairs:
    """Each failure kind files the repair issue whose fix flow addresses it."""

    @pytest.mark.parametrize(
        "fault",
        ["missing-wheel", "no-temp", "encrypted", "invalid-name", "invalid-source"],
    )
    def test_incomplete_marketplace_download_can_report_its_own_import_error(
        self, tmp_path: Path, fault: str
    ) -> None:
        components = tmp_path / "custom_components"
        components.mkdir()
        (components / "__init__.py").touch()
        shutil.copytree(
            bundled_server.BUNDLE.parent,
            components / DOMAIN,
            ignore=shutil.ignore_patterns("bundle", "__pycache__"),
        )
        bundle = components / DOMAIN / "bundle"
        if fault == "no-temp":
            bundle.symlink_to(bundled_server.BUNDLE, target_is_directory=True)
        if fault in {"encrypted", "invalid-name", "invalid-source"}:
            common = bundle / "common"
            common.mkdir(parents=True)
            for name in ("voluptuous_openapi", "packaging"):
                wheel = next((bundled_server.BUNDLE / "common").glob(f"{name}-*.whl"))
                (common / wheel.name).symlink_to(wheel)
            overlay = bundle / "private-imports.zip"
            if fault == "invalid-source":
                with ZipFile(overlay, "w") as archive:
                    archive.writestr("ruamel/yaml/__init__.py", "from ")
            else:
                overlay.symlink_to(bundled_server.BUNDLE / "private-imports.zip")
            wheel = common / "ruamel_yaml-test.whl"
            with ZipFile(wheel, "w") as archive:
                archive.writestr("METADATA", "example")
                if fault == "invalid-source":
                    archive.writestr("ruamel/yaml/__init__.py", "")
            data = bytearray(wheel.read_bytes())
            directory = data.index(b"PK\x01\x02")
            if fault == "encrypted":
                # Set the encryption flag in the local header and central directory.
                data[6] |= 1
                data[directory + 8] |= 1
            elif fault == "invalid-name":
                data[directory + 9] |= 8  # UTF-8 filename
                data[directory + 46] = 255
            wheel.write_bytes(data)
        # A reload retains previously imported YAML types and masks a broken download.
        probe = """
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from homeassistant import loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import frame, issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry, async_test_home_assistant

if sys.argv[1] == "no-temp":
    tempfile.tempdir = str(Path.cwd() / "unavailable-temp-dir")

from custom_components.ha_mcp_tools.const import CONF_ENTRY_TYPE, DOMAIN, ISSUE_PACKAGE_FAILED
from custom_components.ha_mcp_tools.config_flow import HaMcpToolsConfigFlow

async def check():
    async with async_test_home_assistant(config_dir=str(Path.cwd())) as hass:
        frame.async_setup(hass)
        hass.data.pop(loader.DATA_CUSTOM_COMPONENTS)
        await check_entries(hass)

async def check_entries(hass):
    for kind in ("tools", "server"):
        entry = MockConfigEntry(domain=DOMAIN, data={CONF_ENTRY_TYPE: kind},
            version=HaMcpToolsConfigFlow.VERSION, minor_version=HaMcpToolsConfigFlow.MINOR_VERSION)
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR, entry.state
        issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PACKAGE_FAILED)
        assert issue and not issue.is_fixable and issue.translation_placeholders
        detail = issue.translation_placeholders["detail"]
        expected = {"no-temp": "unavailable-temp-dir", "missing-wheel": "ruamel_yaml", "encrypted": "encrypted",
                    "invalid-name": "utf-8", "invalid-source": "invalid syntax"}
        assert expected[sys.argv[1]] in detail, detail
        key = "bundle_storage_unavailable" if sys.argv[1] == "no-temp" else ISSUE_PACKAGE_FAILED
        assert issue.translation_key == key, issue.translation_key
        catalog = json.loads(Path("custom_components/ha_mcp_tools/strings.json").read_text())
        if kind == "tools":
            assert "server" not in catalog["issues"][issue.translation_key]["title"].lower()
        elif sys.argv[1] == "missing-wheel":
            integration = await loader.async_get_integration(hass, DOMAIN)
            diagnostics = await integration.async_get_platform("diagnostics")
            summary = (await diagnostics.async_get_config_entry_diagnostics(hass, entry))["server"]
            assert summary["running"] is False
            assert summary["startup_error"]["issue_id"] == ISSUE_PACKAGE_FAILED
        ir.async_delete_issue(hass, DOMAIN, ISSUE_PACKAGE_FAILED)

asyncio.run(check())
"""
        subprocess.run(
            [sys.executable, "-c", probe, fault],
            cwd=tmp_path,
            check=True,
        )

    async def test_complete_marketplace_update_before_cold_start_needs_only_restart(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _, entry = await new_manager(hass, token=True)
        detail = (
            "The running component and the downloaded wheel have different versions."
        )

        def downloaded_update() -> None:
            raise bundled_server.LoadedVersionMismatch(detail)

        monkeypatch.setattr(embedded_server, "prepare_server", downloaded_update)

        await esetup.async_bring_up_server(hass, entry)

        issues = ir.async_get(hass)
        issue = issues.async_get_issue(DOMAIN, ISSUE_RESTART_NEEDED)
        assert issue and issue.is_fixable and issue.data
        assert issue.data["detail"] == detail
        assert issues.async_get_issue(DOMAIN, ISSUE_PACKAGE_FAILED) is None
        assert DATA_MANAGER not in hass.data.get(DOMAIN, {})

    async def test_shadowed_private_dependency_prevents_start_and_explains_why(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        name = "custom_components.ha_mcp_tools._bundled.uncalled_for"
        monkeypatch.setitem(sys.modules, name, ModuleType("foreign_dependency"))
        _, entry = await new_manager(hass, token=True)

        await esetup.async_bring_up_server(hass, entry)

        issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PACKAGE_FAILED)
        assert issue is not None and not issue.is_fixable
        assert issue.translation_placeholders
        assert name in issue.translation_placeholders["detail"]
        assert "foreign_dependency" in issue.translation_placeholders["detail"]
        assert DATA_MANAGER not in hass.data.get(DOMAIN, {})

    async def test_shared_pydantic_replaced_after_core_import_files_a_repair(
        self, hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import pydantic

        monkeypatch.setattr(pydantic, "__version__", "0.0.1")
        _, entry = await new_manager(hass, token=True)
        await esetup.async_bring_up_server(hass, entry)

        issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_RESTART_NEEDED)
        assert issue and issue.is_fixable and issue.data
        detail = issue.data["detail"]
        assert isinstance(detail, str)
        assert "Core loaded pydantic 0.0.1" in detail
        assert DATA_MANAGER not in hass.data.get(DOMAIN, {})

    async def test_package_failure_files_package_issue_and_skips_webhook(
        self, hass: HomeAssistant, collaborators: _Collaborators
    ) -> None:
        entry = add_server_entry(hass)
        collaborators.start.side_effect = esetup.EmbeddedServerError(
            "No module named 'jsonref'", kind="package"
        )

        await esetup.async_bring_up_server(hass, entry)

        collaborators.stop.assert_awaited_once()  # teardown ran
        assert DATA_MANAGER not in hass.data.get(DOMAIN, {})
        collaborators.register_webhook.assert_not_awaited()
        collaborators.register_llm_api.assert_not_awaited()
        issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PACKAGE_FAILED)
        assert issue is not None
        assert issue.is_fixable is False
        assert issue.translation_placeholders == {"detail": "No module named 'jsonref'"}

    async def test_start_failure_files_start_issue(
        self, hass: HomeAssistant, collaborators: _Collaborators
    ) -> None:
        entry = add_server_entry(hass)
        collaborators.start.side_effect = esetup.EmbeddedServerError(
            "bind failed", kind="start"
        )

        await esetup.async_bring_up_server(hass, entry)

        assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_START_FAILED)

    async def test_a_missing_credential_asks_for_a_token_in_repairs(
        self, hass: HomeAssistant, collaborators: _Collaborators
    ) -> None:
        entry = add_server_entry(hass)
        collaborators.start.side_effect = esetup.EmbeddedServerError(
            "invalid_token", kind="token"
        )

        await esetup.async_bring_up_server(hass, entry)

        issue = ir.async_get(hass).async_get_issue(DOMAIN, esetup.ISSUE_TOKEN_NEEDED)
        assert issue is not None
        # The repair's form replaces the token on this entry, and says why the
        # stored one stopped working.
        assert issue.is_fixable is True
        assert issue.data == {"entry_id": entry.entry_id, "reason": "invalid_token"}

    async def test_unexpected_error_files_start_issue(
        self, hass: HomeAssistant, collaborators: _Collaborators
    ) -> None:
        entry = add_server_entry(hass)
        # Server started, but webhook registration raised a non-EmbeddedServerError.
        collaborators.register_webhook.side_effect = RuntimeError("register boom")

        await esetup.async_bring_up_server(hass, entry)

        collaborators.stop.assert_awaited_once()
        assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_START_FAILED)


def test_a_bundle_fault_beside_a_stale_shared_module_never_asks_for_an_image_update():
    """A bundled package's violation is a redownload; a stale shared module is a restart."""
    from custom_components.ha_mcp_tools.dependency_diagnostics import (
        DependencyViolation,
        describe_dependency_failure,
    )

    bundled = DependencyViolation(
        package="pygments",
        installed="2.10.0",
        requirement="pygments>=2.13",
        required_by="rich 15.0.0",
        bundled=True,
    )
    stale = bundled_server.LoadedVersionMismatch(
        "certifi 2026.1.1 is loaded but 2026.10.19 is installed"
    )

    message = describe_dependency_failure(None, [bundled], [], loaded_errors=(stale,))

    assert "official image" not in message
    assert "Restart Home Assistant to load the installed package version." in message


async def test_removing_the_last_entry_with_a_broken_bundle_cleans_up(
    hass: HomeAssistant, hass_owner_user: MockUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's removal still revokes the old account and clears the bundle's card."""
    from custom_components.ha_mcp_tools import repairs, yaml_rt

    user = await hass.auth.async_create_user(
        "HA-MCP server", group_ids=[GROUP_ID_ADMIN]
    )
    refresh_token = await hass.auth.async_create_refresh_token(
        user,
        client_name="HA-MCP",
        token_type=TOKEN_TYPE_LONG_LIVED_ACCESS_TOKEN,
        access_token_expiration=timedelta(days=365),
    )
    error = ImportError("damaged bundle")
    monkeypatch.setattr(yaml_rt, "BUNDLE_ERROR", error)
    # A damaged bundle leaves the server modules unimportable.
    monkeypatch.setitem(sys.modules, esetup.__name__, None)
    entry = add_server_entry(
        hass,
        data={DATA_SERVER_USER_ID: user.id, DATA_REFRESH_TOKEN_ID: refresh_token.id},
    )
    repairs.create_bundle_issue(hass, entry, error)  # as its failed setup did

    await hass.config_entries.async_remove(entry.entry_id)

    assert hass.auth.async_get_refresh_token(refresh_token.id) is None
    assert await hass.auth.async_get_user(user.id) is None
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PACKAGE_FAILED) is None


async def test_an_offline_export_stages_the_servers_data_directory(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server caches its data directory the first time it is loaded."""
    from custom_components.ha_mcp_tools import settings_transfer

    monkeypatch.setenv("HA_MCP_CONFIG_DIR", "/somewhere/else")
    add_server_entry(hass)
    load = settings_transfer.server_module
    seen: list[str] = []

    def load_recording_the_directory(name: str) -> ModuleType:
        seen.append(os.environ["HA_MCP_CONFIG_DIR"])
        return load(name)

    monkeypatch.setattr(
        settings_transfer, "server_module", load_recording_the_directory
    )

    await settings_transfer.async_export(hass)

    # Already in place when the server package is first loaded.
    assert seen == [hass.config.path(".ha_mcp")]
