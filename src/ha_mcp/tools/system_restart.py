"""Restart request behind ha_restart (pre-checks, then homeassistant.restart)."""

import asyncio
import logging
from typing import Any

import httpx

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from .._version import is_embedded
from ..client.exceptions import (
    HomeAssistantCommandNotSent,
    HomeAssistantNotReached,
    http_failure_status,
)
from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .core_refusals import failure_warning
from .flow_translations import configured_language, fetch_flow_strings, flow_text
from .helpers import exception_to_structured_error, raise_tool_error

logger = logging.getLogger(__name__)

# Embedded mode: delay before the restart fires, so ha_restart's reply flushes
# to the client first. Same value as tools_dev.SELF_ACTION_FLUSH_DELAY_S.
EMBEDDED_RESTART_DELAY_S = 1.0

# Strong references to in-flight deferred restarts (the event loop holds tasks
# only weakly).
RESTART_TASKS: set[asyncio.Task[None]] = set()


def _reply_lost_after_dispatch(error: Exception) -> bool:
    """Whether the restart went out and only its answer was lost.

    Core stops while the call is open, so this is what a restart that worked
    looks like to its caller: a dropped connection, or the proxy's 502/503/504
    (the Supervisor answers 502 for the app's call on Home Assistant OS).
    """
    if isinstance(error, (HomeAssistantCommandNotSent, HomeAssistantNotReached)):
        # Failed WebSocket upgrades, even when the proxy returned 5xx, and a
        # redirect the client did not follow.
        return False
    if isinstance(error, HomeAssistantConnectionError):
        # A connection or pool acquisition that failed sent nothing, and a
        # reply that timed out on an open connection is not a restart: Core
        # closes the connection when it stops.
        return not error.timed_out and not isinstance(
            error.__cause__, (httpx.ConnectError, httpx.PoolTimeout)
        )
    return http_failure_status(error) in {502, 503, 504}


def _schedule_embedded_restart(client: Any, data: dict[str, Any]) -> None:
    """Fire ``homeassistant.restart`` after this tool's reply has flushed."""

    async def _restart() -> None:
        await asyncio.sleep(EMBEDDED_RESTART_DELAY_S)
        try:
            await client.call_service("homeassistant", "restart", data)
        except Exception as exc:
            # No caller left to answer; WARNING is the level HA surfaces.
            if _reply_lost_after_dispatch(exc):
                logger.warning(
                    "Deferred Home Assistant restart dispatched; HA closed the "
                    "connection before replying (expected): %s",
                    exc,
                )
            else:
                logger.warning("Deferred Home Assistant restart failed", exc_info=True)

    task = asyncio.get_running_loop().create_task(_restart())
    RESTART_TASKS.add(task)
    task.add_done_callback(RESTART_TASKS.discard)


async def _core_info(client: Any, msg_type: str, warnings: list[str]) -> dict[str, Any]:
    """Core's reply to an info command; empty, with the reason in
    ``warnings``, when Core refused or did not answer it."""
    try:
        info: dict[str, Any] = await client.run_ws_command({"type": msg_type})
    except (HomeAssistantConnectionError, HomeAssistantCommandError) as exc:
        warnings.append(failure_warning(f"{msg_type} failed", exc))
        return {}
    return info


async def _safe_mode_description(client: Any) -> str | None:
    """Core's description of the restart service's ``safe_mode`` field, in
    Home Assistant's language; None when Core's strings could not be read."""
    language, _ = await configured_language(client, "safe_mode")
    strings = await fetch_flow_strings(
        client, "homeassistant", "services", language=language
    )
    return flow_text(
        strings or {},
        "homeassistant",
        "services.restart.fields.safe_mode.description",
        None,
    )


async def _embedded_precheck(client: Any, *, safe_mode: bool) -> list[str]:
    """Refuse what Core would refuse; return the warnings for the reply."""
    warnings = [
        "Calls may fail while this server starts. Try again after a few seconds."
    ]
    if safe_mode:
        described = await _safe_mode_description(client)
        warnings.append(
            f"safe_mode: {described or 'no description could be read.'} "
            "This server is a custom integration, so it stays down until "
            "Home Assistant is next restarted normally."
        )
    # A missing field (a renamed key) means the check was not made,
    # so it warns like an unanswered command instead of passing silently.
    recorder = await _core_info(client, "recorder/info", warnings)
    if not isinstance(recorder.get("migration_in_progress"), bool):
        warnings.append(
            "Could not read the recorder status to check for a database "
            "upgrade; Home Assistant refuses to restart during one."
        )
    elif recorder.get("migration_in_progress"):
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_LOCKED,
                "A database upgrade is in progress - restart refused",
                details=(
                    "Home Assistant cannot restart while the recorder "
                    "is upgrading its database."
                ),
                context={"recorder": recorder},
                suggestions=[
                    (
                        "Wait for the upgrade to finish, then call "
                        "ha_restart(confirm=True) again"
                    )
                ],
            )
        )
    backup = await _core_info(client, "backup/info", warnings)
    state = backup.get("state")
    if not isinstance(state, str):
        warnings.append(
            "Could not read the backup status to check for a running "
            "backup; Home Assistant cannot restart during one."
        )
    elif state != "idle":
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_LOCKED,
                f"Backup manager is busy ({state}) - restart refused",
                details=(
                    "Home Assistant cannot restart while the backup manager is "
                    "busy creating, receiving or restoring one."
                ),
                context={"backup_state": state},
                suggestions=[
                    (
                        "Wait for the backup to finish, then call "
                        "ha_restart(confirm=True) again"
                    )
                ],
            )
        )
    return warnings


async def restart_home_assistant(
    client: Any, *, confirm: bool, safe_mode: bool = False
) -> dict[str, Any]:
    """Validate the config, then restart Home Assistant."""
    if not confirm:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "Restart not confirmed",
                details=(
                    "You must set confirm=True to restart Home Assistant. "
                    "This is a safety measure to prevent accidental restarts."
                ),
                suggestions=[
                    'Pre-check config via ha_get_system_health(include=["config_check"])',
                    "Call ha_restart(confirm=True) to proceed with restart",
                    "Consider using ha_reload_core() for config-only changes",
                ],
            )
        )

    awaiting_restart_reply = False
    data = {"safe_mode": safe_mode}
    try:
        # Check configuration first as a safety measure
        config_result = await client.check_config()
        if config_result.get("result") != "valid":
            errors = config_result.get("errors") or []
            raise_tool_error(
                create_error_response(
                    ErrorCode.CONFIG_INVALID,
                    "Configuration is invalid - restart aborted",
                    details=(
                        "Home Assistant configuration has errors. "
                        "Fix the errors before restarting."
                    ),
                    context={"config_errors": errors},
                )
            )

        if is_embedded():
            # This server runs inside HA and stops with it: on HAOS the
            # restart call never returns before Core is killed, so reply
            # first and restart after (#2691). Core's refusal during a
            # database upgrade would then reach nobody, so read Core's own
            # flag first (#2632). Same for a running backup: Supervisor refuses
            # to stop Core during one, and the frontend's restart dialog holds
            # the restart while the backup manager is not idle.
            warnings = await _embedded_precheck(client, safe_mode=safe_mode)

            _schedule_embedded_restart(client, data)
            return {
                "success": True,
                "message": (
                    "Home Assistant restart scheduled. This MCP server runs "
                    "inside Home Assistant and goes down with it; calls fail "
                    "until it is back."
                ),
                "warnings": warnings,
            }

        awaiting_restart_reply = True
        await client.call_service("homeassistant", "restart", data)

        return {
            "success": True,
            "message": "Home Assistant restart initiated.",
            "warnings": [
                (
                    "Connection will be lost during restart. "
                    "Wait for Home Assistant to become available again."
                )
            ],
        }

    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        if awaiting_restart_reply and _reply_lost_after_dispatch(e):
            return {
                "success": True,
                "message": (
                    "Home Assistant restart initiated. "
                    "Connection was closed as expected during restart."
                ),
            }

        exception_to_structured_error(e)
        return None  # unreachable: exception_to_structured_error always raises
