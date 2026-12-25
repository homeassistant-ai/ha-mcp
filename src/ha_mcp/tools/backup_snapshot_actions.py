"""The ``scope="snapshot"`` actions of ``ha_manage_backup``, and Home
Assistant's backup settings among them.

The Backups settings page reads the automatic-backup settings with
``backup/config/info`` and the backup locations with ``backup/agents/info``,
and writes the settings with ``backup/config/update``. With a Supervisor, the
location a backup goes to by default is Supervisor's ``default_backup_mount``
(``/mounts``). Each is sent as given and answered in Home Assistant's words.
"""

from __future__ import annotations

from collections.abc import Awaitable
from typing import TYPE_CHECKING, Any, TypedDict

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from .backup_access import refuse_retention_change, require_backup_param
from .backup_snapshot import (
    create_backup,
    delete_backup,
    list_backups,
    supervisor_refusal,
)
from .backup_snapshot_restore import restore_backup
from .backup_update_settings import (
    add_update_backup_settings,
    configure_update_backup_settings,
    send_settings,
)
from .core_refusals import raise_core_refusal
from .helpers import (
    exception_to_structured_error,
    extract_tool_error_message,
    raise_tool_error,
    structured_error_body,
)
from .util_helpers import refuse_redacted_values

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp import Context


class SnapshotCall(TypedDict):
    """The tool's snapshot parameters by name; ``parts`` is the ``include_*``
    selection of a custom backup."""

    name: str | None
    locations: list[str] | None
    backup_id: str | None
    restore_homeassistant: bool | None
    restore_database: bool | None
    restore_addons: list[str] | None
    restore_folders: list[str] | None
    parts: dict[str, Any]
    restore_password: str | None
    confirm: bool
    limit: int
    backup_settings: dict[str, Any] | None
    update_backup_settings: dict[str, Any] | None
    default_backup_mount: str | None


async def _core_part(client: HomeAssistantClient, command: str, part: str) -> Any:
    """The ``part`` of Core's answer to ``command``."""
    try:
        answer = await client.run_ws_command({"type": command})
    except HomeAssistantCommandError as refusal:
        raise_core_refusal(command, refusal)
    return answer.get(part)


async def _automatic_settings(client: HomeAssistantClient) -> Any:
    return await _core_part(client, "backup/config/info", "config")


async def _default_mount(client: HomeAssistantClient) -> Any:
    """Supervisor's default backup location, None for its own local storage."""
    from .app_supervisor_calls import _supervisor_api_call

    mounts = (await _supervisor_api_call(client, "/mounts")).get("result") or {}
    return mounts.get("default_backup_mount")


async def _list(client: HomeAssistantClient, limit: int) -> dict[str, Any]:
    """Core's snapshots, with the settings and locations the other actions take."""
    result = await add_update_backup_settings(client, await list_backups(client, limit))
    result["backup_settings"] = await _automatic_settings(client)
    result["locations"] = await _core_part(client, "backup/agents/info", "agents")
    if await supervisor_refusal(client) is None:
        result["default_backup_mount"] = await _default_mount(client)
    return result


async def _configure_automatic(
    client: HomeAssistantClient, settings: dict[str, Any]
) -> None:
    try:
        await send_settings(client, "backup/config/update", settings)
    except HomeAssistantCommandError as refusal:
        raise_core_refusal(
            "Home Assistant refused the backup settings",
            refusal,
            # The keys only: a password may be among the values.
            context={"backup_settings": sorted(settings)},
        )


async def _configure_default_mount(client: HomeAssistantClient, mount: str) -> None:
    from .app_supervisor_calls import _supervisor_api_call

    await _supervisor_api_call(
        client,
        "/mounts/options",
        method="POST",
        data={"default_backup_mount": mount or None},
    )


async def _read_back(result: dict[str, Any], key: str, read: Awaitable[Any]) -> None:
    """Put the stored setting into ``result``; the change is made, so a read
    that fails is a warning."""
    try:
        result[key] = await read
    except (ToolError, HomeAssistantConnectionError) as err:
        result.setdefault("warnings", []).append(extract_tool_error_message(str(err)))


async def configure_backups(
    client: HomeAssistantClient,
    *,
    backup_settings: dict[str, Any] | None,
    update_backup_settings: dict[str, Any] | None,
    default_backup_mount: str | None,
) -> dict[str, Any]:
    """Send each setting given to Home Assistant as given, and return those
    settings as it holds them then."""
    if (
        not backup_settings
        and not update_backup_settings
        and default_backup_mount is None
    ):
        require_backup_param(
            "backup_settings, update_backup_settings or default_backup_mount",
            None,
            "snapshot",
            "configure",
        )
    refuse_retention_change(
        {**(update_backup_settings or {}), **(backup_settings or {})}
    )
    if backup_settings:
        refuse_redacted_values(backup_settings)
    result: dict[str, Any] = {"success": True}
    applied: list[str] = []
    try:
        if backup_settings:
            await _configure_automatic(client, backup_settings)
            applied.append("backup_settings")
            await _read_back(result, "backup_settings", _automatic_settings(client))
        if update_backup_settings:
            await configure_update_backup_settings(
                client, update_backup_settings, result
            )
            applied.append("update_backup_settings")
        if default_backup_mount is not None:
            await _configure_default_mount(client, default_backup_mount)
            applied.append("default_backup_mount")
            await _read_back(result, "default_backup_mount", _default_mount(client))
    except (ToolError, HomeAssistantConnectionError) as err:
        body = (
            structured_error_body(err)
            if isinstance(err, ToolError)
            else exception_to_structured_error(err, raise_error=False)
        )
        if body is None:
            raise
        # What was stored before the refused setting.
        raise_tool_error({**body, "applied": applied} if applied else body)
    return result


async def run_snapshot_action(
    client: HomeAssistantClient,
    action: str,
    ctx: Context | None,
    given: SnapshotCall,
) -> dict[str, Any]:
    """Route a ``scope="snapshot"`` action to its handler."""
    if action == "create":
        return await create_backup(
            client,
            given["name"],
            ctx=ctx,
            locations=given["locations"],
            **given["parts"],
        )
    if action == "list":
        return await _list(client, given["limit"])
    if action == "configure":
        return await configure_backups(
            client,
            backup_settings=given["backup_settings"],
            update_backup_settings=given["update_backup_settings"],
            default_backup_mount=given["default_backup_mount"],
        )
    backup_id = require_backup_param(
        "backup_id", given["backup_id"], "snapshot", action
    )
    if action == "delete":
        return await delete_backup(client, backup_id, given["confirm"], ctx=ctx)
    return await restore_backup(
        client,
        backup_id,
        given["restore_database"],
        ctx=ctx,
        restore_homeassistant=given["restore_homeassistant"],
        restore_addons=given["restore_addons"],
        restore_folders=given["restore_folders"],
        restore_password=given["restore_password"],
    )
