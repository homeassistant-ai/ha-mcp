"""Home Assistant's backup-before-update settings for ``ha_manage_backup``.

The Backups settings page reads and writes them with Core's
``hassio/update/config/info`` and ``hassio/update/config/update``, which Core
registers only where its hassio integration runs (a Supervisor installation).
Core answers them only to an administrator, and Supervisor's proxy refuses
every ``hassio/`` command an app sends, so ha-mcp running as the app can
neither read nor change them; both refusals carry the code ``unauthorized``.
"""

from typing import Any, NoReturn

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .component_api import UNKNOWN_COMMAND_CODE
from .core_contract import command_payload
from .helpers import core_error_message, raise_core_refusal, raise_tool_error

_INFO = "hassio/update/config/info"
_UPDATE = "hassio/update/config/update"
_UNAUTHORIZED = "unauthorized"
_EXPECTED = frozenset({UNKNOWN_COMMAND_CODE, _UNAUTHORIZED})
_WHO_MAY = (
    "Home Assistant answers them only to an administrator, and not to ha-mcp "
    "running as the Home Assistant app (add-on), whose hassio/ commands "
    "Supervisor blocks"
)


async def read_update_backup_settings(
    client: HomeAssistantClient,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Core's ``info`` answer; None without a Supervisor, and None with a
    warning when the read failed."""
    try:
        reply = await client.send_websocket_message(
            {"type": _INFO}, expected_error_codes=_EXPECTED
        )
    except HomeAssistantConnectionError as err:
        reason = str(err)
    else:
        if reply.get("success"):
            return reply.get("result"), []
        if reply.get("error_code") == UNKNOWN_COMMAND_CODE:
            return None, []
        reason = core_error_message(reply.get("error", ""))
        if reply.get("error_code") == _UNAUTHORIZED:
            reason = f"{reason}: {_WHO_MAY}"
    return None, [
        f"Home Assistant's backup-before-update settings could not be read ({reason})"
    ]


async def add_update_backup_settings(
    client: HomeAssistantClient, result: dict[str, Any]
) -> dict[str, Any]:
    """``result`` with Core's settings as ``update_backup_settings``, where
    Home Assistant has them."""
    settings, warnings = await read_update_backup_settings(client)
    if settings is not None:
        result["update_backup_settings"] = settings
    if warnings:
        result["warnings"] = [*result.get("warnings", []), *warnings]
    return result


def _raise_refusal(reply: dict[str, Any], settings: dict[str, Any]) -> NoReturn:
    code = reply.get("error_code")
    if code == UNKNOWN_COMMAND_CODE:
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                core_error_message(reply.get("error", "")),
                context={"ha_error_code": code},
                suggestions=[
                    (
                        "Home Assistant registers these settings' commands only with "
                        "its Supervisor (hassio) integration, on Home Assistant OS or "
                        "a Supervised installation"
                    )
                ],
            )
        )
    if code == _UNAUTHORIZED:
        raise_tool_error(
            create_error_response(
                ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
                "Home Assistant refused the backup-before-update settings "
                f"({core_error_message(reply.get('error', ''))}): {_WHO_MAY}.",
                context={"ha_error_code": code},
                suggestions=[
                    (
                        "Change them in Home Assistant's Backups settings, or through "
                        "ha-mcp running as the embedded server or standalone with an "
                        "administrator's token"
                    )
                ],
            )
        )
    raise_core_refusal(
        "Home Assistant refused the backup-before-update settings",
        reply,
        context={"update_backup_settings": settings},
    )


async def send_settings(
    client: HomeAssistantClient,
    command: str,
    settings: dict[str, Any],
    expected_error_codes: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """Core's reply to ``command`` with ``settings`` as given."""
    try:
        return await client.send_websocket_message(
            command_payload(command, settings),
            expected_error_codes=expected_error_codes,
        )
    except HomeAssistantCommandNotSent:
        raise  # Core never had it, so nothing can have been applied.
    except HomeAssistantConnectionError as err:
        raise_tool_error(
            create_error_response(
                ErrorCode.CONNECTION_FAILED,
                f"Home Assistant did not answer the settings change ({err}); "
                "it may have been applied",
                suggestions=[
                    (
                        "Read the settings with ha_manage_backup(scope='snapshot', "
                        "action='list') before retrying"
                    )
                ],
            )
        )


async def configure_update_backup_settings(
    client: HomeAssistantClient, settings: dict[str, Any], result: dict[str, Any]
) -> None:
    """Send ``settings`` to Core as given and put the settings Core holds then
    in ``result``."""
    reply = await send_settings(client, _UPDATE, settings, _EXPECTED)
    if not reply.get("success"):
        _raise_refusal(reply, settings)
    await add_update_backup_settings(client, result)
