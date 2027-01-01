"""Snapshot restore for ``ha_manage_backup(scope="snapshot", action="restore")``.

Restores through Home Assistant's ``backup/restore``. Home Assistant backs
nothing up before a restore, and neither does this. Shared backup plumbing lives
in ``backup_snapshot.py``.
"""

import asyncio
import logging
from typing import Any

from ha_mcp._vendor.fastmcp import Context
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.websockets.exceptions import ConnectionClosed

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import HomeAssistantWebSocketClient
from ..errors import ErrorCode, create_error_response
from .backup_snapshot import (
    BACKUP_MAX_WAIT_S,
    BACKUP_PROGRESS_INTERVAL_S,
    _automatic_backup_settings,
    _component_agent,
    _dedicated_ws,
    _failure_hint,
    _skip_replayed,
)
from .helpers import exception_to_structured_error, raise_tool_error, safe_progress
from .no_component import no_component_only

logger = logging.getLogger(__name__)

# Beside Home Assistant's answer to a restore of nothing, "Unknown error".
_NOT_SELECTED = (
    "Nothing was selected to restore: name apps or folders of the backup in "
    "restore_addons or restore_folders"
)
# Core's ``backup/restore`` code for a password that does not open the backup.
_WRONG_KEY_CODE = "password_incorrect"
_OTHER_KEY = (
    "The backup was made with another encryption key than the one sent: "
    "restore_password takes the key it was made with"
)


def _backup_protected(entry: dict[str, Any]) -> bool:
    """Whether a ``backup/info`` or ``backup/details`` entry is encrypted.

    ``protected`` is per agent (AgentBackupStatus), not top-level; a backup
    is encrypted as a whole, so any agent reporting it decides.
    """
    agents = entry.get("agents")
    if not isinstance(agents, dict):
        return False
    return any(a.get("protected") for a in agents.values() if isinstance(a, dict))


async def _restore_agent(client: HomeAssistantClient, target: dict[str, Any]) -> str:
    """The agent to restore ``target`` from, among those that hold it: the
    first one Home Assistant restores from without downloading the backup, as
    the component reads from Core's backup manager. A single agent leaves
    nothing to pick, so that restore also works in safe mode, where no
    component is loaded."""
    agent_ids: list[str] = list(target.get("agents") or {})
    if len(agent_ids) == 1:
        return agent_ids[0]
    picked = await _component_agent(client, "backup_restore_agent", agent_ids=agent_ids)
    if picked is not None:
        return picked
    return _restore_agent_without_component(agent_ids)


@no_component_only
def _restore_agent_without_component(agent_ids: list[str]) -> str:
    """Local and Supervisor locations need no download."""
    return next(
        (a for a in agent_ids if a.startswith(("hassio.", "backup."))),
        agent_ids[0],
    )


def _drain_events(
    queue: asyncio.Queue[dict[str, Any]], events: list[dict[str, Any]]
) -> None:
    """Move the events still in ``queue`` into ``events``."""
    while not queue.empty():
        events.append(queue.get_nowait().get("event") or {})


async def _send_restore(
    ws_client: HomeAssistantWebSocketClient,
    params: dict[str, Any],
    ctx: Context | None,
) -> str | None:
    """Send ``backup/restore``; return a warning when Home Assistant took it but never replied.

    Core restarts inside the restore command, and Supervisor stops Core before
    its restore job reports done, so a real restore usually ends the wait with
    the connection closing instead of a reply, or, for a long Supervisor
    restore, with the command timeout. A restore event that is not ``failed``
    tells that apart from a connection lost before Home Assistant took the
    restore; it does not prove the restore finished. Heartbeats continue while
    it waits. Core refuses the restore while another operation runs.
    """
    loop = asyncio.get_running_loop()
    started = loop.time()
    sub_id, queue = await ws_client.subscribe_command("backup/subscribe_events")
    events: list[dict[str, Any]] = []

    async def _collect() -> None:
        try:
            while True:
                await safe_progress(
                    ctx,
                    progress=round(loop.time() - started),
                    message="waiting for the restore",
                )
                try:
                    message = await asyncio.wait_for(
                        queue.get(), timeout=BACKUP_PROGRESS_INTERVAL_S
                    )
                except TimeoutError:
                    continue
                events.append(message.get("event") or {})
        except asyncio.QueueShutDown:
            return

    collector: asyncio.Task[None] | None = None
    try:
        _skip_replayed(queue)
        collector = asyncio.create_task(_collect())
        # A Supervisor restore can run for minutes before Core goes down.
        await ws_client.send_command(
            "backup/restore", _wait_timeout=BACKUP_MAX_WAIT_S, **params
        )
        return None
    except HomeAssistantCommandNotSent:
        # Another client's restore event must not read as this one's.
        raise
    except (
        HomeAssistantConnectionError,
        HomeAssistantCommandTimeout,
        # send_command passes a failed send on unwrapped; the frame may have
        # reached Home Assistant all the same.
        OSError,
        ConnectionClosed,
    ) as err:
        # The close can come before the collector read the last events.
        _drain_events(queue, events)
        restore = [e for e in events if e.get("manager_state") == "restore_backup"]
        if not restore or restore[-1].get("state") == "failed":
            raise
        if isinstance(err, HomeAssistantCommandTimeout):
            return (
                "Home Assistant took the restore but did not answer within "
                f"{BACKUP_MAX_WAIT_S} seconds; it may still be running. "
                "Check its state before retrying."
            )
        return (
            "Home Assistant accepted the restore but did not confirm it "
            "before the connection closed, as its restart does; check "
            "its state once it is back before retrying."
        )
    finally:
        if collector is not None:
            collector.cancel()
        await ws_client.release_subscription(sub_id)


def _check_restore_request(
    target: dict[str, Any],
    *,
    restore_database: bool,
    addons: list[str],
    folders: list[str],
    is_supervised: bool,
) -> None:
    """Refuse what Home Assistant accepts but does not restore as asked.

    An HA-MCP safeguard: Core rejects none of these. The rest it judges
    itself, and its refusal is passed on. All reasons are reported at once.
    """
    reasons = []
    if not is_supervised:
        if restore_database and not target.get("database_included"):
            reasons.append(
                "restore_database=true, but the backup has no database: Home "
                "Assistant would delete the current one and restore none"
            )
    else:
        # Supervisor logs an app or folder the backup lacks and carries on, so
        # the restore would report success without it.
        held = {a.get("slug") for a in target.get("addons") or []}
        if missing := [a for a in addons if a not in held]:
            reasons.append(f"the backup holds no apps {missing}")
        held = set(target.get("folders") or [])
        if missing := [f for f in folders if f not in held]:
            reasons.append(f"the backup holds no folders {missing}")
    if reasons:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Restore not started: " + "; ".join(reasons),
                context={"backup_id": target.get("backup_id")},
                suggestions=[
                    (
                        "List snapshots with ha_manage_backup(scope='snapshot', "
                        "action='list') to see what the backup holds"
                    )
                ],
            )
        )


def _restore_outcome(restarts: bool, unconfirmed: str | None) -> tuple[str, list[str]]:
    """The restore's ``(status, warnings)``. Supervisor restores apps and
    folders alone without stopping Core, whose answer then ends the restore."""
    warnings = [unconfirmed] if unconfirmed else []
    if restarts:
        return "Restore initiated - Home Assistant will restart", [
            "Home Assistant is restarting. Connection will be temporarily lost.",
            *warnings,
        ]
    return "Restore initiated" if unconfirmed else "Restore completed", warnings


async def restore_backup(
    client: HomeAssistantClient,
    backup_id: str,
    restore_database: bool | None = None,
    ctx: Context | None = None,
    *,
    restore_homeassistant: bool | None = None,
    restore_addons: list[str] | None = None,
    restore_folders: list[str] | None = None,
    restore_password: str | None = None,
) -> dict[str, Any]:
    """
    Restore Home Assistant from a backup (DESTRUCTIVE - use with caution).

    Args:
        client: Home Assistant REST client
        backup_id: Backup ID to restore
        restore_database: Whether to restore the database; ``None`` restores
            it with the configuration when the backup contains it.
        ctx: Optional FastMCP context for progress heartbeats during the wait
        restore_homeassistant: Whether to restore Home Assistant's
            configuration; ``None`` restores it when the backup contains it
        restore_addons: Slugs of the apps (add-ons) to restore; none by
            default, as in Home Assistant's own restore dialog
        restore_folders: Folders to restore; none by default
        restore_password: The backup's encryption key; ``None`` tries the one
            in Home Assistant's backup settings
    """
    addons = restore_addons or []
    folders = restore_folders or []
    try:
        async with _dedicated_ws(client) as ws_client:
            details = await ws_client.send_command(
                "backup/details", backup_id=backup_id
            )
            target = details["result"]["backup"]
            if target is None:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.RESOURCE_NOT_FOUND,
                        f"Backup '{backup_id}' not found",
                        context={
                            "agent_errors": details["result"].get("agent_errors") or {}
                        },
                        suggestions=[
                            (
                                "List snapshots with ha_manage_backup(scope='snapshot', "
                                "action='list') before retrying"
                            )
                        ],
                    )
                )

            create, is_supervised = await _automatic_backup_settings(client, ws_client)
            password = restore_password or create.get("password")
            if restore_homeassistant is None:
                restore_homeassistant = bool(target.get("homeassistant_included"))
            if restore_database is None:
                restore_database = restore_homeassistant and bool(
                    target.get("database_included")
                )
            _check_restore_request(
                target,
                restore_database=restore_database,
                addons=addons,
                folders=folders,
                is_supervised=is_supervised,
            )
            restore_params: dict[str, Any] = {
                "backup_id": backup_id,
                "agent_id": await _restore_agent(client, target),
                "restore_homeassistant": restore_homeassistant,
                "restore_database": restore_database,
                "restore_addons": addons,
                "restore_folders": folders,
            }
            # Only an encrypted backup takes a key; Home Assistant checks it.
            if password and _backup_protected(target):
                restore_params["password"] = password

            unconfirmed = await _send_restore(ws_client, restore_params, ctx)
        status, warnings = _restore_outcome(
            restore_homeassistant or restore_database, unconfirmed
        )
        return {
            "success": True,
            "backup_id": backup_id,
            "status": status,
            "restore_homeassistant": restore_homeassistant,
            "restore_database": restore_database,
            "restore_addons": addons,
            "restore_folders": folders,
            **({"warnings": warnings} if warnings else {}),
        }

    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error restoring backup: {e}")
        selected = restore_homeassistant or restore_database or addons or folders
        exception_to_structured_error(
            e,
            context={"tool": "restore_backup", "backup_id": backup_id},
            suggestions=[
                _OTHER_KEY
                if getattr(e, "code", None) == _WRONG_KEY_CODE
                else _failure_hint(e, "what the backup holds")
                if selected
                else _NOT_SELECTED
            ],
        )
        return None  # unreachable: exception_to_structured_error always raises
