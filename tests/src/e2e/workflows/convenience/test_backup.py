"""
Backup Tools E2E Tests

NOTE: Run these tests with the Docker test environment:
    export HAMCP_ENV_FILE=tests/.env.test && uv run pytest tests/src/e2e/workflows/convenience/test_backup.py -v

Or ensure Docker test environment is running:
    cd tests && docker compose up -d

Tests for backup MCP tools that provide safety mechanisms:
- Backup creation (fast, local, encrypted)
- Backup restoration (with safety mechanisms)

These tools are critical for configuration safety and disaster recovery.
"""

import asyncio
import json
import logging
import os
import time

import pytest
from haos_runtime import (
    HA_MCP_DEV_ADDON_SLUG,
    is_haos_backend_selected,
    is_haos_inaddon_mode,
)

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.cleanup import CleanupSteps

logger = logging.getLogger(__name__)


def _error_message(data: dict) -> str:
    error = data.get("error", {})
    return error.get("message", str(error)) if isinstance(error, dict) else str(error)


async def _create_snapshot(mcp_client, arguments: dict) -> dict:
    """Create a snapshot backup, again once if a file vanished mid-archive.

    Core archives /config while files in it keep changing: its stores save
    through a temporary file in .storage that is then renamed into place (a
    registry saves up to 10 s after a change, so earlier tests leave saves
    pending). A file that disappears mid-archive fails the whole backup, and
    Core logs "Error adding <file> to tarfile: [Errno 2] No such file or
    directory". That write has landed by the time the job fails, so a second
    backup archives settled files. Only an error logged during this attempt
    counts (the log keeps earlier ones); any other failure is returned as it
    came.
    """
    before = await _vanished_mid_archive(mcp_client)
    data = await safe_call_tool(mcp_client, "ha_manage_backup", arguments)
    if data.get("success") or not await _vanished_mid_archive(mcp_client) - before:
        return data
    logger.warning("A file vanished while Core archived it; creating the backup again")
    return await safe_call_tool(mcp_client, "ha_manage_backup", arguments)


async def _vanished_mid_archive(mcp_client) -> set[str]:
    """Core's logged "file vanished while archiving" errors, one key each."""
    async with MCPAssertions(mcp_client) as mcp:
        logs = await mcp.call_tool_success(
            "ha_get_logs", {"source": "system", "search": "to tarfile"}
        )
    return {
        f"{entry.get('timestamp')} {json.dumps(entry.get('message'))}"
        for entry in (logs.get("data") or logs).get("entries", [])
        if "No such file or directory" in json.dumps(entry.get("message"))
    }


@pytest.mark.convenience
class TestBackupTools:
    """Test backup tools for configuration safety."""

    async def test_backup_create_with_auto_name(self, mcp_client):
        """
        Test: Create backup with auto-generated name

        This test validates that backups can be created quickly without
        specifying a name, using automatic naming.
        """

        logger.info("💾 Testing backup creation with auto-generated name...")

        try:
            # Create backup without name (auto-generated)
            logger.info("📦 Creating backup (auto-named)...")
            data = await _create_snapshot(
                mcp_client, {"scope": "snapshot", "action": "create"}
            )

            logger.info(f"📦 Backup creation result: {data}")

            # Check if backup password is configured
            if not data.get("success"):
                error = data.get("error", {})
                error_msg = (
                    error.get("message", str(error))
                    if isinstance(error, dict)
                    else str(error)
                )
                if "password" in error_msg.lower():
                    logger.warning(
                        "⚠️ Test environment doesn't have default backup password configured"
                    )
                    pytest.skip("Test environment missing default backup password")
                else:
                    raise AssertionError(f"Backup creation failed: {error_msg}")

            # Verify backup was created successfully
            assert "backup_id" in data, "No backup_id returned"
            assert "name" in data, "No backup name returned"
            assert data["name"].startswith("MCP_Backup_"), (
                f"Unexpected backup name: {data['name']}"
            )
            # The seed configures no automatic-backup agents, so the backup
            # lands on Home Assistant's default agent: local storage.
            assert set(data["agents"]) & {"backup.local", "hassio.local"}, (
                f"Backup not on the local agent: {data['agents']}"
            )

            backup_name = data["name"]
            backup_id = data["backup_id"]

            logger.info(f"✅ Backup created: {backup_name} (ID: {backup_id})")

            # Verify backup completed (tool waits for completion)
            assert "status" in data, "No status returned"
            assert "completed" in data["status"].lower(), (
                f"Backup did not complete: {data['status']}"
            )

            # Log backup details
            if "duration_seconds" in data:
                logger.info(f"⏱️ Backup duration: {data['duration_seconds']} seconds")

            logger.info("✅ Backup test completed successfully")

        except Exception as e:
            logger.error(f"❌ Backup creation test failed: {e}")
            raise

    async def test_backup_create_with_custom_name(self, mcp_client):
        """
        Test: Create backup with custom name

        This test validates that backups can be created with user-specified names.
        """

        logger.info("💾 Testing backup creation with custom name...")

        try:
            # Create backup with custom name
            custom_name = f"E2E_Test_Backup_{int(time.time())}"
            logger.info(f"📦 Creating backup: {custom_name}...")

            data = await _create_snapshot(
                mcp_client,
                {"scope": "snapshot", "action": "create", "name": custom_name},
            )

            logger.info(f"📦 Backup creation result: {data}")

            # Check if backup password is configured
            if not data.get("success"):
                error = data.get("error", {})
                error_msg = (
                    error.get("message", str(error))
                    if isinstance(error, dict)
                    else str(error)
                )
                if "password" in error_msg.lower():
                    logger.warning(
                        "⚠️ Test environment doesn't have default backup password configured"
                    )
                    pytest.skip("Test environment missing default backup password")
                else:
                    raise AssertionError(f"Backup creation failed: {error_msg}")

            # Verify backup was created successfully
            assert "backup_id" in data, "No backup_id returned"
            assert data["name"] == custom_name, (
                f"Backup name mismatch: {data['name']} != {custom_name}"
            )

            backup_id = data["backup_id"]

            logger.info(f"✅ Backup created: {custom_name} (ID: {backup_id})")

            # Verify backup completed (tool waits for completion)
            assert "completed" in data["status"].lower(), (
                f"Backup did not complete: {data['status']}"
            )

            logger.info("✅ Custom name backup test completed successfully")

        except Exception as e:
            logger.error(f"❌ Custom name backup creation test failed: {e}")
            raise

    @pytest.mark.slow
    async def test_backup_restore_validation(self, mcp_client):
        """
        Test: Backup restore validation (without actually restoring)

        This test validates that restore properly checks for backup existence
        and provides helpful error messages, WITHOUT actually performing a restore.

        TODO: Actual restore testing would be valuable but tricky to implement.
        Would need to verify system state before/after restore, handle HA restart,
        and ensure test environment can recover. See GitHub wiki tech debt section.
        """

        logger.info("🔄 Testing backup restore validation...")

        try:
            # Test 1: Try to restore non-existent backup
            logger.info("🔍 Testing restore with non-existent backup ID...")
            data = await safe_call_tool(
                mcp_client,
                "ha_manage_backup",
                {
                    "scope": "snapshot",
                    "action": "restore",
                    "backup_id": "nonexistent_backup_id_12345",
                },
            )

            logger.info(f"📊 Restore validation result: {data}")

            # Should fail with helpful error
            assert data.get("success") is False, (
                "Expected restore to fail for non-existent backup"
            )
            error = data.get("error", {})
            error_msg = (
                error.get("message", str(error))
                if isinstance(error, dict)
                else str(error)
            )
            assert "not found" in error_msg.lower(), (
                f"Expected 'not found' error, got: {error_msg}"
            )
            # Verify helpful guidance is provided (either in suggestion or as a key)
            suggestion = error.get("suggestion", "") if isinstance(error, dict) else ""
            assert suggestion or "available_backups" in data, (
                "Should provide guidance on available backups"
            )
            logger.info("✅ Restore validation provides helpful feedback")

            logger.info("✅ Backup restore validation test completed successfully")

        except Exception as e:
            logger.error(f"❌ Backup restore validation test failed: {e}")
            raise

    async def test_backup_naming_an_app_that_is_not_installed(self, mcp_client):
        """Supervisor makes the backup without an app it does not have, and the
        result lists the apps the backup holds; on a Core install Home
        Assistant's backup manager refuses any app itself."""
        params = {
            "scope": "snapshot",
            "action": "create",
            "include_addons": [HA_MCP_DEV_ADDON_SLUG, "e2e_not_installed"],
        }
        async with MCPAssertions(mcp_client) as mcp:
            if not is_haos_backend_selected():
                await mcp.call_tool_failure(
                    "ha_manage_backup",
                    params,
                    expected_error="Addons and folders are not supported by core backup",
                )
                return
            data = await mcp.call_tool_success("ha_manage_backup", params)
        assert [app["slug"] for app in data["addons"]] == [HA_MCP_DEV_ADDON_SLUG]

    async def test_snapshot_list(self, mcp_client):
        """
        Test: List full HA snapshot tarballs (scope='snapshot', action='list').

        Read-only inventory via HA's WebSocket ``backup/info`` (issue #1586) —
        lets a caller discover backup IDs / confirm a backup landed without
        already knowing an ID. No restart, no mutation.
        """

        logger.info("📋 Testing snapshot list...")

        data = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {"scope": "snapshot", "action": "list"},
        )

        logger.info(f"📋 Snapshot list result: {data}")

        assert data.get("success") is True, f"Snapshot list failed: {data}"
        assert "backups" in data, "No 'backups' key in list result"
        assert isinstance(data["backups"], list), "'backups' should be a list"
        assert "count" in data and "total" in data, "Missing count/total keys"
        # Each entry exposes the discovery fields a caller needs.
        for entry in data["backups"]:
            assert "backup_id" in entry
            assert "date" in entry
        # Only a Supervisor install has Home Assistant's backup-before-update
        # settings, and Supervisor refuses them to the app, which says so.
        settings_warnings = [
            w for w in data.get("warnings", []) if "before-update" in w
        ]
        if is_haos_inaddon_mode():
            assert "update_backup_settings" not in data, data
            assert settings_warnings, data
        elif is_haos_backend_selected():
            assert isinstance(data["update_backup_settings"], dict), data
            assert not settings_warnings, data
        else:
            assert "update_backup_settings" not in data, data
            assert not settings_warnings, data

        # What create and configure take. Supervisor's local storage and Core's
        # are each named by their own agent.
        assert data["backup_settings"]["create_backup"], data
        local = "hassio.local" if is_haos_backend_selected() else "backup.local"
        assert local in [where["agent_id"] for where in data["locations"]], data
        assert ("default_backup_mount" in data) is is_haos_backend_selected(), data

        logger.info(f"✅ Snapshot list returned {data['count']} backup(s)")

    async def test_automatic_backup_settings_are_changed(self, mcp_client):
        """Each backend's route to Core's settings, and with a Supervisor to its
        default backup location, accepts the change, not only the read."""
        call = {"scope": "snapshot", "action": "configure"}
        async with MCPAssertions(mcp_client) as mcp:
            listing = await mcp.call_tool_success(
                "ha_manage_backup", {"scope": "snapshot", "action": "list"}
            )
            before = listing["backup_settings"]["create_backup"]["include_database"]
            try:
                changed = await mcp.call_tool_success(
                    "ha_manage_backup",
                    {
                        **call,
                        "backup_settings": {
                            "create_backup": {"include_database": not before}
                        },
                    },
                )
                create = changed["backup_settings"]["create_backup"]
                assert create["include_database"] is not before
            finally:
                with CleanupSteps() as cleanup, cleanup.step():
                    await mcp.call_tool_success(
                        "ha_manage_backup",
                        {
                            **call,
                            "backup_settings": {
                                "create_backup": {"include_database": before}
                            },
                        },
                    )
            if is_haos_backend_selected():
                local = await mcp.call_tool_success(
                    "ha_manage_backup", {**call, "default_backup_mount": ""}
                )
                assert local["default_backup_mount"] is None

    async def test_backup_config_password_retrieval(self, mcp_client):
        """
        Test: Verify backup configuration and password retrieval

        This test ensures the backup tools can retrieve the default backup
        password from Home Assistant configuration.
        """

        logger.info("🔑 Testing backup configuration password retrieval...")

        try:
            # Create a backup (which internally retrieves config/password)
            logger.info("📦 Creating backup to test config retrieval...")
            data = await _create_snapshot(
                mcp_client, {"scope": "snapshot", "action": "create"}
            )

            logger.info(f"📦 Backup result: {data}")

            # If backup succeeded, config was retrieved successfully
            if data.get("success"):
                logger.info("✅ Backup config and password retrieved successfully")
                assert "note" in data, "Should include encryption note"
                assert "password" in data["note"].lower(), (
                    "Should mention password in note"
                )
            else:
                # Check if error is about missing password
                error = data.get("error", {})
                error_msg = (
                    error.get("message", str(error))
                    if isinstance(error, dict)
                    else str(error)
                )
                if "password" in error_msg.lower():
                    logger.warning(
                        "⚠️ Test environment doesn't have default backup password configured"
                    )
                    pytest.skip("Test environment missing default backup password")
                else:
                    raise AssertionError(
                        f"Unexpected backup creation error: {error_msg}"
                    )

            logger.info("✅ Password retrieval test completed successfully")

        except Exception as e:
            logger.error(f"❌ Password retrieval test failed: {e}")
            raise


@pytest.mark.convenience
class TestSnapshotDelete:
    """E2E coverage for scope='snapshot', action='delete' (#1861).

    ``ENABLE_SNAPSHOT_DELETE=true`` is set for the whole e2e suite (see
    conftest.py) so these guard paths are reachable; production defaults
    the feature off. Guard-rejection tests don't need an actual backup on
    disk, since most guards run before or independent of state; the success
    path lowers ``snapshot_delete_min_age_days`` to 0 for the duration of
    the test so a just-created backup clears the age floor.

    Skipped entirely on the HAOS inaddon tier: that tier runs the real dev
    add-on against its own Supervisor-managed ``options.json`` (i.e.
    ``config.yaml``'s shipped ``enable_snapshot_delete=false`` default),
    which this suite has no per-run override mechanism for — unlike the
    container-embedded / HAOS-embedded tiers, which get the setting via a
    seeded ``backup_settings.json`` override file (there is no in-process
    server to seed a file for; overriding would mean POSTing to the real
    Supervisor options API).
    """

    @pytest.fixture(autouse=True)
    def _skip_on_haos_inaddon(self):
        if os.environ.get("HAOS_TEST_MODE", "external") == "inaddon":
            pytest.skip(
                "HAOS inaddon tier has no mechanism to override the real "
                "add-on's Supervisor-managed enable_snapshot_delete option "
                "(shipped default is false)"
            )

    async def test_delete_requires_confirm(self, mcp_client):
        logger.info("🗑️ Testing snapshot delete without confirm...")

        data = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {"scope": "snapshot", "action": "delete", "backup_id": "does-not-matter"},
        )

        assert data.get("success") is False, "Expected delete without confirm to fail"
        assert "confirm" in _error_message(data).lower()

    async def test_delete_nonexistent_backup_id(self, mcp_client):
        logger.info("🗑️ Testing snapshot delete of a nonexistent backup id...")

        data = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {
                "scope": "snapshot",
                "action": "delete",
                "backup_id": "nonexistent_backup_id_12345",
                "confirm": True,
            },
        )

        assert data.get("success") is False, (
            "Expected delete to fail for a nonexistent backup"
        )
        assert "not found" in _error_message(data).lower()

    async def test_delete_refuses_freshly_created_backup(self, mcp_client):
        """The default 7-day age floor blocks deleting a backup created
        moments ago — proves the guard is live end-to-end, not just at the
        unit level.

        A second, newer backup is created after the target so the target
        is NOT also the single newest snapshot — otherwise the newest-
        snapshot guard (checked first; see backup_snapshot.py) would fire instead
        of the age-floor guard this test is meant to isolate, since a
        freshly created backup with nothing after it is trivially "newest"
        in a shared test container.
        """
        logger.info("🗑️ Testing snapshot delete refuses a too-young backup...")

        created = await _create_snapshot(
            mcp_client,
            {
                "scope": "snapshot",
                "action": "create",
                "name": f"E2E_Delete_TooYoung_{int(time.time())}",
            },
        )
        if not created.get("success"):
            if "password" in _error_message(created).lower():
                pytest.skip("Test environment missing default backup password")
            raise AssertionError(f"Backup creation failed: {_error_message(created)}")
        backup_id = created["backup_id"]

        await asyncio.sleep(1.1)

        newer = await _create_snapshot(
            mcp_client,
            {
                "scope": "snapshot",
                "action": "create",
                "name": f"E2E_Delete_TooYoung_Newer_{int(time.time())}",
            },
        )
        assert newer.get("success") is True, (
            f"Second backup creation failed: {_error_message(newer)}"
        )

        data = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {
                "scope": "snapshot",
                "action": "delete",
                "backup_id": backup_id,
                "confirm": True,
            },
        )

        assert data.get("success") is False, (
            "Expected delete to be refused for a freshly created backup"
        )
        assert "days" in _error_message(data).lower()

    @pytest.mark.external_only
    async def test_delete_succeeds_with_age_floor_disabled(
        self, mcp_client, monkeypatch
    ):
        """Full happy path: with the age floor disabled, an old-enough
        (non-newest) ad-hoc backup can actually be deleted end-to-end.

        ``external_only``: monkeypatch.setenv cannot reach an out-of-process
        server (container-embedded / HAOS embedded / inaddon / stdio); the
        guard-rejection tests above already exercise the real delete path
        end-to-end under those backends. Collection-time marker rather than
        a runtime skip so the mass-skip ceilings account for it (#2245).
        """
        logger.info("🗑️ Testing snapshot delete success path...")

        from ha_mcp.config import reset_global_settings

        monkeypatch.setenv("SNAPSHOT_DELETE_MIN_AGE_DAYS", "0")
        reset_global_settings()

        # Two backups so the target is never the single newest snapshot.
        target = await _create_snapshot(
            mcp_client,
            {
                "scope": "snapshot",
                "action": "create",
                "name": f"E2E_Delete_Target_{int(time.time())}",
            },
        )
        if not target.get("success"):
            if "password" in _error_message(target).lower():
                pytest.skip("Test environment missing default backup password")
            raise AssertionError(f"Backup creation failed: {_error_message(target)}")

        # Guarantee a distinct, strictly-later `date` for the second backup —
        # `_newest_backup_id` picks the newest by date, and two creates close
        # enough together could otherwise tie under coarse timestamp
        # precision, making `target` spuriously look like the newest.
        await asyncio.sleep(1.1)

        newer = await _create_snapshot(
            mcp_client,
            {
                "scope": "snapshot",
                "action": "create",
                "name": f"E2E_Delete_Newer_{int(time.time())}",
            },
        )
        assert newer.get("success") is True, (
            f"Second backup creation failed: {_error_message(newer)}"
        )

        backup_id = target["backup_id"]
        data = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {
                "scope": "snapshot",
                "action": "delete",
                "backup_id": backup_id,
                "confirm": True,
            },
        )

        assert data.get("success") is True, f"Snapshot delete failed: {data}"
        assert data["backup_id"] == backup_id

        # Verify it's actually gone via the list action.
        listing = await safe_call_tool(
            mcp_client,
            "ha_manage_backup",
            {"scope": "snapshot", "action": "list"},
        )
        remaining_ids = {b["backup_id"] for b in listing["backups"]}
        assert backup_id not in remaining_ids, (
            "Deleted backup_id still present in snapshot list"
        )

        logger.info("✅ Snapshot delete success path completed")
