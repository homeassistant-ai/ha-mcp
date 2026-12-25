"""``ha_manage_backup(scope="snapshot", action="restore")`` on Core's backup integration.

A restore reads from an agent that holds the backup, follows the backup for
the database and, like Home Assistant's restore dialog, restores only the
apps (add-ons) and folders it is given (#2786). Core's refusals are passed on;
only a request it would mishandle is refused before it.

Core runs every restore (``_backup_snapshot_core``): on a Core install it
leaves the restore for its restart (``.HA_RESTORE``), on a Supervisor install
it asks the Supervisor for it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient
from ha_mcp.errors import ErrorCode
from ha_mcp.tools import backup_snapshot_restore
from ha_mcp.tools.backup_snapshot_restore import restore_backup

from .._backup_core import manage_backup
from .._backup_snapshot_core import (
    PASSWORD,
    REMOTE,
    BackupInstall,
    Heartbeats,
    after_core_receives,
    agent_backup,
    drop_after_what_core_sent,
    instead_of_core,
    no_answer_from_now,
    spy_on_release,
)
from .._backup_snapshot_core import backup_install as backup_install
from .._backup_snapshot_core import either_client as either_client
from .._backup_snapshot_core import tool_sockets as tool_sockets
from .._card_definitions_core import CardIndex
from .._card_definitions_core import card_index as card_index
from .._card_definitions_core import fresh_card_state as fresh_card_state
from .._command_faults import received
from .._held_command import held_command
from .._tool_errors import error_body, error_of
from .._ws_transport import abort_transport

ACCEPTED = "Home Assistant accepted the restore but did not confirm it"


async def _core_backup(install: BackupInstall, **fields: Any) -> str:
    """A backup Core's local agent holds; ``fields`` go to ``backup/generate``."""
    return await install.generate(
        **{"agent_ids": ["backup.local"], "password": PASSWORD, **fields}
    )


class TestWhatIsRestored:
    async def test_unknown_backup_is_not_found_and_nothing_runs(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """An agent that failed to look for the backup is named, not hidden."""
        await backup_install.core(remote=True)
        backup_install.remote.unreachable = "unreachable"

        with pytest.raises(ToolError) as exc_info:
            await restore_backup(core_client, "nope")

        assert ErrorCode.RESOURCE_NOT_FOUND.value in str(exc_info.value)
        assert REMOTE in str(exc_info.value)
        assert await backup_install.listed() == {}
        assert backup_install.restarts == 0

    @pytest.mark.parametrize(
        ("agent_ids", "expected"),
        [
            pytest.param([REMOTE], REMOTE, id="remote-only"),
            pytest.param([REMOTE, "backup.local"], "backup.local", id="core-local"),
        ],
    )
    @pytest.mark.usefixtures("fresh_card_state")
    async def test_restore_reads_from_an_agent_that_holds_the_backup(
        self,
        hass: HomeAssistant,
        either_client: HomeAssistantClient,
        backup_install: BackupInstall,
        agent_ids: list[str],
        expected: str,
    ) -> None:
        """Local storage needs no download; a remote-only backup restores from
        there. With the component the installed frontend makes the choice, as in
        its restore dialog; without it the server does."""
        await backup_install.core(remote=True)
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install, agent_ids=agent_ids)

        with received(hass, "backup/restore") as seen:
            await restore_backup(either_client, target)

        assert seen["backup/restore"][0]["agent_id"] == expected
        assert backup_install.restarts == 1

    @pytest.mark.usefixtures("fresh_card_state")
    async def test_restore_reads_a_mount_copy_from_the_mount(
        self, either_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """A backup stored on a network mount and off-site restores from the mount."""
        supervisor = await backup_install.supervisor(mounts=("nas",), remote=True)
        await backup_install.configure(password=PASSWORD)
        target = supervisor.add_backup("old", locations=("nas",))
        backup_install.remote.hold(agent_backup(target, "old"))

        await restore_backup(either_client, target)

        assert [r["location"] for r in supervisor.restores] == ["nas"]

    async def test_a_backup_in_one_place_needs_no_pick(
        self,
        component_core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        card_index: CardIndex,
    ) -> None:
        """A restore was refused when the frontend could not be read, though
        only one location held the backup."""
        card_index.frontend.unreadable()
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)

        await restore_backup(component_core_client, target)

        assert backup_install.restarts == 1

    async def test_a_restore_whose_location_cannot_be_picked_does_not_start(
        self,
        component_core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        card_index: CardIndex,
    ) -> None:
        """Several locations hold the backup, and only the frontend's code
        says which one a restore reads."""
        card_index.frontend.unreadable()
        await backup_install.core(remote=True)
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install, agent_ids=[REMOTE, "backup.local"])

        with pytest.raises(ToolError):
            await restore_backup(component_core_client, target)

        assert await backup_install.restore_request() is None
        assert backup_install.restarts == 0

    @pytest.mark.parametrize(
        ("included", "requested", "expected"),
        [
            pytest.param(True, None, True, id="default-with-database"),
            pytest.param(False, None, False, id="default-without-database"),
            pytest.param(True, False, False, id="core-may-keep-its-database"),
        ],
    )
    async def test_restore_database_follows_the_backup_unless_given(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        included: bool,
        requested: bool | None,
        expected: bool,
    ) -> None:
        """The database follows the backup unless given; a Core install may keep its own."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install, include_database=included)

        result = await restore_backup(core_client, target, restore_database=requested)

        restore = await backup_install.restore_request()
        assert restore is not None
        assert restore["restore_database"] is expected
        assert result["restore_database"] is expected

    @pytest.mark.parametrize(
        ("given", "apps", "folders"),
        [
            pytest.param({}, [], [], id="default-none"),
            pytest.param(
                {"restore_addons": ["core_ssh"], "restore_folders": ["ssl"]},
                ["core_ssh"],
                ["ssl"],
                id="given-pass-through",
            ),
        ],
    )
    async def test_restore_takes_only_the_apps_and_folders_it_is_given(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        given: dict[str, Any],
        apps: list[str],
        folders: list[str],
    ) -> None:
        """Home Assistant's restore dialog starts with no apps or folders ticked.

        Restoring every one the backup holds would also roll back the
        configuration and data of each app.
        """
        supervisor = await backup_install.supervisor()
        await backup_install.configure(password=PASSWORD)
        target = supervisor.add_backup(
            "old", apps=("core_ssh", "core_mosquitto"), folders=("share", "ssl")
        )

        result = await restore_backup(core_client, target, **given)

        restore = supervisor.restores[0]
        assert (restore.get("addons") or [], restore.get("folders") or []) == (
            apps,
            folders,
        )
        assert (result["restore_addons"], result["restore_folders"]) == (apps, folders)

    async def test_a_backup_of_apps_alone_restores_its_app(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """Asked for the configuration such a backup lacks, Supervisor refuses
        the whole restore."""
        supervisor = await backup_install.supervisor()
        await backup_install.configure(password=PASSWORD)
        target = supervisor.add_backup(
            "app", homeassistant=False, database=False, apps=("core_ssh",)
        )

        result = await restore_backup(core_client, target, restore_addons=["core_ssh"])

        [restore] = supervisor.restores
        assert (restore["homeassistant"], restore["addons"]) == (False, ["core_ssh"])
        assert result["restore_homeassistant"] is False
        assert result["status"] == "Restore completed"
        assert "warnings" not in result

    async def test_a_restore_that_selects_nothing_says_what_to_name(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """Core answers it with "Unknown error" alone, as for a backup of apps
        restored by its id."""
        supervisor = await backup_install.supervisor()
        await backup_install.configure(password=PASSWORD)
        target = supervisor.add_backup(
            "app", homeassistant=False, database=False, apps=("core_ssh",)
        )

        with pytest.raises(ToolError) as refused:
            await restore_backup(core_client, target)

        assert "restore_addons" in error_of(refused)["suggestion"]
        assert supervisor.restores == []

    async def test_restore_leaves_the_configuration_out_when_told_to(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """Taking one app from a full backup must not roll the configuration
        back; Core refuses the backup's database without it."""
        supervisor = await backup_install.supervisor()
        await backup_install.configure(password=PASSWORD)
        target = supervisor.add_backup("old", apps=("core_ssh",))

        await restore_backup(
            core_client,
            target,
            restore_homeassistant=False,
            restore_addons=["core_ssh"],
        )

        [restore] = supervisor.restores
        assert (restore["homeassistant"], restore["addons"]) == (False, ["core_ssh"])

    @pytest.mark.parametrize(
        ("supervised", "included", "given", "core_says"),
        [
            pytest.param(
                True,
                True,
                {"restore_database": False},
                "Restore database must match backup",
                id="supervisor-database-left-out",
            ),
            pytest.param(
                True,
                False,
                {"restore_database": True},
                "Restore database must match backup",
                id="supervisor-no-database",
            ),
            pytest.param(
                False,
                True,
                {"restore_addons": ["core_ssh"]},
                "Addons and folders are not supported in core restore",
                id="core-apps",
            ),
            pytest.param(
                False,
                True,
                {"restore_folders": ["share"]},
                "Addons and folders are not supported in core restore",
                id="core-folders",
            ),
        ],
    )
    async def test_a_restore_home_assistant_refuses_gets_its_refusal(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        supervised: bool,
        included: bool,
        given: dict[str, Any],
        core_says: str,
    ) -> None:
        """Core judges the request, not a copy of its rules that can go stale."""
        if supervised:
            supervisor = await backup_install.supervisor()
            target = supervisor.add_backup("old", database=included)
        else:
            await backup_install.core()
            target = await _core_backup(backup_install, include_database=included)
        await backup_install.configure(password=PASSWORD)

        with pytest.raises(ToolError) as exc_info:
            await restore_backup(core_client, target, **given)

        assert core_says in error_of(exc_info)["message"]
        hint = (
            "List snapshots with ha_manage_backup(scope='snapshot', action='list') "
            "to see what the backup holds"
        )
        assert error_of(exc_info)["suggestions"] == [hint]
        assert error_body(exc_info)["ha_error_code"]
        assert await backup_install.restore_request() is None
        if supervised:
            assert supervisor.restores == []

    @pytest.mark.parametrize(
        ("supervised", "given", "reasons"),
        [
            pytest.param(
                False,
                {"restore_database": True},
                ["the backup has no database"],
                id="core-would-delete-its-database",
            ),
            pytest.param(
                True,
                {
                    "restore_addons": ["core_ssh", "core_mosquitto"],
                    "restore_folders": ["media"],
                },
                ["the backup holds no apps ['core_mosquitto']", "no folders ['media']"],
                id="supervisor-skips-what-the-backup-lacks",
            ),
        ],
    )
    async def test_a_restore_home_assistant_would_mishandle_is_refused(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        supervised: bool,
        given: dict[str, Any],
        reasons: list[str],
    ) -> None:
        """Home Assistant refuses neither: a Core install loses its history, and
        a Supervisor reports a restore without the app as done."""
        if supervised:
            supervisor = await backup_install.supervisor()
            target = supervisor.add_backup(
                "old", database=False, apps=("core_ssh",), folders=("share",)
            )
        else:
            await backup_install.core()
            target = await _core_backup(backup_install, include_database=False)
        await backup_install.configure(password=PASSWORD)

        with pytest.raises(ToolError) as exc_info:
            await restore_backup(core_client, target, **given)

        assert error_of(exc_info)["code"] == "VALIDATION_INVALID_PARAMETER"
        for reason in reasons:
            assert reason in error_of(exc_info)["message"]
        assert await backup_install.restore_request() is None
        if supervised:
            assert supervisor.restores == []

    @pytest.mark.parametrize("encrypted", [True, False], ids=["encrypted", "plain"])
    async def test_password_is_sent_only_for_an_encrypted_backup(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        encrypted: bool,
    ) -> None:
        """Home Assistant refuses a restore whose password does not fit the backup."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        if not encrypted:
            await backup_install.command(
                "backup/config/update", agents={"backup.local": {"protected": False}}
            )
        target = await _core_backup(backup_install)

        await restore_backup(core_client, target)

        restore = await backup_install.restore_request()
        assert restore is not None
        assert restore["password"] == (PASSWORD if encrypted else None)

    async def test_restoring_an_unencrypted_backup_needs_no_password(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """The apps and folders given are still restored."""
        supervisor = await backup_install.supervisor()
        target = supervisor.add_backup(
            "old", apps=("core_ssh",), folders=("share",), password=None
        )

        await restore_backup(
            core_client, target, restore_addons=["core_ssh"], restore_folders=["share"]
        )

        assert supervisor.operations == ["restore"]
        restore = supervisor.restores[0]
        assert "password" not in restore
        assert (restore["addons"], restore["folders"]) == (["core_ssh"], ["share"])


class TestNoBackupBeforehand:
    async def test_a_restore_makes_no_backup(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """Home Assistant makes none, and a full backup the user did not ask for
        takes a retention slot."""
        await backup_install.core()
        await backup_install.configure(agent_ids=["backup.local"], password=PASSWORD)
        target = await _core_backup(backup_install)

        await restore_backup(core_client, target)

        assert list(await backup_install.listed()) == [target]
        assert backup_install.restarts == 1

    async def test_a_refused_restore_names_the_backup(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """The backup was made with another password than the default one."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install, password="an-older-password")

        with pytest.raises(ToolError) as exc_info:
            await restore_backup(core_client, target)

        assert error_body(exc_info)["backup_id"] == target
        assert "restore_password" in str(error_of(exc_info)["suggestions"])
        assert list(await backup_install.listed()) == [target]
        assert backup_install.restarts == 0

    async def test_a_backup_made_with_an_older_key_restores_with_that_key(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """Only the key of today's settings was sent, so it could not be restored."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install, password="an-older-password")

        result = await manage_backup(
            core_client,
            scope="snapshot",
            action="restore",
            backup_id=target,
            restore_password="an-older-password",
        )

        assert result["success"] is True
        assert "an-older-password" not in str(result)
        assert backup_install.restarts == 1


class TestTheAnswer:
    async def test_restore_home_assistant_answered_carries_no_unconfirmed_warning(
        self, core_client: HomeAssistantClient, backup_install: BackupInstall
    ) -> None:
        """A reply confirms the restore; warning otherwise invites a needless check."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)

        result = await restore_backup(core_client, target)

        assert not [w for w in result["warnings"] if "did not" in w]

    async def test_restart_for_the_restore_is_not_a_failure(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        tool_sockets: list[HomeAssistantWebSocketClient],
    ) -> None:
        """Home Assistant restarts before it answers a real restore.

        Reporting that as a failure invites a retry: a second restore.
        """
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)
        backup_install.on_restart = lambda: drop_after_what_core_sent(tool_sockets[-1])

        result = await restore_backup(core_client, target)

        assert result["warnings"][-1].startswith(ACCEPTED)
        assert backup_install.restarts == 1

    async def test_restore_events_read_only_after_the_close_still_count(
        self,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        tool_sockets: list[HomeAssistantWebSocketClient],
    ) -> None:
        """The close can come before the tool read Home Assistant's events.

        Here it reads none while the restore runs: its client stopped taking
        heartbeats.
        """
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)
        backup_install.on_restart = lambda: drop_after_what_core_sent(tool_sockets[-1])

        result = await restore_backup(
            core_client, target, ctx=Heartbeats(stalled=True).context
        )

        assert result["warnings"][-1].startswith(ACCEPTED)

    async def test_restore_still_running_at_the_timeout_is_not_a_failure(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A long Supervisor restore can outlast the command timeout."""
        supervisor = await backup_install.supervisor()
        target = supervisor.add_backup("old", password=None)
        supervisor.hold = True
        monkeypatch.setattr(backup_snapshot_restore, "BACKUP_MAX_WAIT_S", 0.1)

        result = await restore_backup(core_client, target)

        assert result["warnings"][-1].startswith(
            "Home Assistant took the restore but did not answer within"
        )
        supervisor.release()
        await hass.async_block_till_done()

    async def test_restore_home_assistant_never_took_is_a_failure_when_closed(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        tool_sockets: list[HomeAssistantWebSocketClient],
    ) -> None:
        """Without a restore event the close does not show a restore started."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)

        with (
            instead_of_core(
                hass, "backup/restore", lambda: abort_transport(tool_sockets[-1])
            ),
            pytest.raises(ToolError),
        ):
            await restore_backup(core_client, target)

        assert backup_install.restarts == 0

    async def test_restore_home_assistant_never_took_is_a_failure_at_the_timeout(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)
        monkeypatch.setattr(backup_snapshot_restore, "BACKUP_MAX_WAIT_S", 0.1)

        async with held_command(hass, "backup/restore"):
            with pytest.raises(ToolError, match="timeout"):
                await restore_backup(core_client, target)

    async def test_restore_never_sent_is_a_failure(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        tool_sockets: list[HomeAssistantWebSocketClient],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another client's restore event must not read as this one's."""
        await backup_install.core()
        await backup_install.configure(password=PASSWORD)
        target = await _core_backup(backup_install)

        with (
            after_core_receives(
                hass,
                "backup/subscribe_events",
                lambda: no_answer_from_now(monkeypatch, tool_sockets[-1], "never-sent"),
            ),
            pytest.raises(ToolError),
        ):
            await restore_backup(core_client, target)

        assert backup_install.restarts == 0

    async def test_busy_backup_manager_stops_a_restore(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        tool_sockets: list[HomeAssistantWebSocketClient],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Another operation's replayed event must not read as this restore's."""
        supervisor = await backup_install.supervisor()
        target = supervisor.add_backup("old", password=None)
        supervisor.hold = True
        await backup_install.command("backup/generate", agent_ids=["hassio.local"])
        released: list[AsyncMock] = []

        with (
            after_core_receives(
                hass,
                "backup/subscribe_events",
                lambda: released.append(spy_on_release(monkeypatch, tool_sockets[-1])),
            ),
            pytest.raises(ToolError, match="busy"),
        ):
            await restore_backup(core_client, target)

        assert supervisor.restores == []
        released[0].assert_awaited_once()
        supervisor.release()
        await hass.async_block_till_done()


class TestHeartbeats:
    async def test_long_restore_sends_progress_heartbeats_until_it_is_answered(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        backup_install: BackupInstall,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#1861: a restore can run for minutes before Home Assistant replies.

        It finishes only once three heartbeats have been sent; with no gap
        between heartbeats any left running would show at once.
        """
        supervisor = await backup_install.supervisor()
        target = supervisor.add_backup("old", password=None)
        supervisor.hold = True
        monkeypatch.setattr(backup_snapshot_restore, "BACKUP_PROGRESS_INTERVAL_S", 0)

        def finish_after_three(reports: int) -> None:
            if reports == 3:
                supervisor.hold = False
                supervisor.release()

        heartbeats = Heartbeats(finish_after_three)
        await restore_backup(core_client, target, ctx=heartbeats.context)
        sent = len(heartbeats.reports)
        await hass.async_block_till_done()

        assert sent >= 3
        assert len(heartbeats.reports) == sent
