"""Settings export and import on the server's own settings page.

Home Assistant's HA-MCP sidebar panel answers these routes itself, before
its proxy forwards anything, so that it can also move the HA-MCP Server and
File & YAML Tools entries. Every other way of opening the page (standalone,
Docker, the app (add-on), the stdio sidecar) reaches these handlers: they move
the settings files, the File & YAML Tools permissions through the component's
services, and in the app the settings it keeps as Supervisor options.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .. import settings_transfer as transfer
from .._version import is_running_in_addon
from ..config import reset_global_settings
from ..config_registry import LIVE_FEATURE_FIELDS
from ..tools.util_helpers import unwrap_service_response
from ..utils.config_write_lock import get_config_write_lock
from ..utils.data_paths import get_data_dir
from . import _supervisor
from ._handlers_fs import _component_error_reason, _fs_custom_paths_call

if TYPE_CHECKING:
    from ..server import HomeAssistantSmartMCPServer

logger = logging.getLogger(__name__)

# Backup field -> (read service, write service, list key in both).
_TOOLS_SERVICES = {
    "allowed_dirs": ("get_allowed_paths", "set_allowed_paths", "paths"),
    "extra_yaml_keys": ("get_extra_yaml_keys", "set_extra_yaml_keys", "keys"),
}
# Sections whose app-managed fields the app (add-on) keeps as its options.
_APP_SECTIONS = ("features", "backup")
# Names what an export left out, as an import's ``skipped`` does.
SKIPPED_HEADER = "X-HA-MCP-Skipped"


# Imports still finishing after their request was cancelled.
_RUNNING: set[asyncio.Future[dict[str, Any]]] = set()


class TransferFailed(Exception):
    """A refused or failed transfer, with its panel code and HTTP status.

    ``detail`` is the reason the code alone does not tell, such as an error from
    the Supervisor, Home Assistant or the disk."""

    def __init__(self, code: str, status: int, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def _reason(err: Exception) -> str:
    return _component_error_reason(err) or str(err)


def _error(err: TransferFailed) -> JSONResponse:
    body = {"success": False, "error": err.code}
    if err.detail:
        body["detail"] = err.detail
    return JSONResponse(
        body, status_code=err.status, headers={"Cache-Control": "no-store"}
    )


async def _read_body(request: Request) -> Any:
    if request.headers.get("content-type", "").split(";")[0] != "application/json":
        raise TransferFailed("invalid_request", 415)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > transfer.MAX_BYTES:
            raise TransferFailed("too_large", 413)
        body.extend(chunk)
    try:
        return json.loads(body)
    except (ValueError, RecursionError) as err:
        raise TransferFailed("invalid_backup", 400) from err


async def _tools_service(
    server: HomeAssistantSmartMCPServer | None, service: str, data: dict[str, Any]
) -> dict[str, Any]:
    result = await _fs_custom_paths_call(server, service, data)
    reply = unwrap_service_response(result) if isinstance(result, dict) else {}
    if not isinstance(reply, dict) or not reply.get("success", False):
        raise RuntimeError(f"ha_mcp_tools.{service} refused the request")
    return reply


class _PermissionsUnreachable(Exception):
    """OAuth mode's settings page has no user's Home Assistant token to read them."""


def _without_credentials(server: HomeAssistantSmartMCPServer | None) -> bool:
    """OAuth mode outside an MCP call: only a tool call carries a user's token."""
    from .._vendor.fastmcp.server.dependencies import get_access_token

    # OAuth mode's proxy client picks each request's user (as component_api does).
    return (
        server is not None
        and getattr(type(server.client), "current_client", None) is not None
        and get_access_token() is None
    )


async def _tool_services(
    server: HomeAssistantSmartMCPServer | None,
) -> dict[str, Any]:
    """The ``ha_mcp_tools`` services Home Assistant has registered."""
    from ..tools.tools_filesystem import _registered_tool_services

    if server is not None:
        return await _registered_tool_services(server.client) or {}
    from ..client.rest_client import HomeAssistantClient

    client = HomeAssistantClient()
    try:
        return await _registered_tool_services(client) or {}
    finally:
        await client.close()


async def _read_tools(
    server: HomeAssistantSmartMCPServer | None, code: str
) -> dict[str, list[str]] | None:
    """The component's permission lists, or None without File & YAML Tools.

    Fails the transfer with ``code`` when the read fails, so a transfer never
    takes that as "no permissions", and raises
    :class:`_PermissionsUnreachable` without credentials to ask.
    """
    if _without_credentials(server):
        raise _PermissionsUnreachable
    try:
        services = await _tool_services(server)
        if any(read not in services for read, _, _ in _TOOLS_SERVICES.values()):
            return None
        return {
            name: list((await _tools_service(server, read, {}))[key])
            for name, (read, _, key) in _TOOLS_SERVICES.items()
        }
    except Exception as err:
        logger.warning("File & YAML Tools permissions could not be read: %s", err)
        raise TransferFailed(code, 503, _reason(err)) from err


async def _app_options(
    server: HomeAssistantSmartMCPServer, code: str
) -> dict[str, Any]:
    """The app's live Supervisor options; an unreadable answer fails the transfer."""
    options, err = await _supervisor._supervisor_fetch_current_options(
        server.settings.verify_ssl
    )
    if err is not None:
        logger.warning(
            "Settings transfer could not read the app options (%s): %s",
            err.kind,
            err.message,
        )
        raise TransferFailed(code, 500, err.message)
    return options


async def export_bundle(server: HomeAssistantSmartMCPServer | None) -> dict[str, Any]:
    """This server's settings file: no connection, which only the HA entry has."""
    # Waits for an import in progress, which may still roll its writes back.
    async with get_config_write_lock():
        return await _export_bundle(server)


async def _export_bundle(server: HomeAssistantSmartMCPServer | None) -> dict[str, Any]:
    try:
        settings = await asyncio.to_thread(
            transfer.export_server_settings, get_data_dir()
        )
    except transfer.LocalSettingsUnusable as err:
        raise TransferFailed("invalid_server_settings", 400) from err
    if is_running_in_addon() and server is not None:
        live = await _app_options(server, "export_failed")
        for section in _APP_SECTIONS:
            app = {k: live[k] for k in transfer.app_option_fields(section) if k in live}
            settings[section] = {**(settings[section] or {}), **app} or None
        settings = transfer.validate_server_settings(settings, strict=False)
    try:
        tools = await _read_tools(server, "export_failed")
    except _PermissionsUnreachable:
        # Left out, which an import treats as not carried; _export says so.
        tools = None
    bundle = {
        "format": transfer.FORMAT,
        "version": transfer.VERSION,
        "contains_credentials": False,
        "entries": {} if tools is None else {"tools": tools},
        "server_settings": settings,
    }
    if len(_encode(bundle)) > transfer.MAX_BYTES:
        # No import accepts it.
        raise TransferFailed("too_large", 413)
    return bundle


def _encode(bundle: dict[str, Any]) -> bytes:
    return json.dumps(bundle, ensure_ascii=False).encode("utf-8")


async def _export(
    server: HomeAssistantSmartMCPServer | None, request: Request
) -> Response:
    try:
        if await _read_body(request) != {}:
            raise TransferFailed("invalid_request", 400)
        bundle = await export_bundle(server)
    except TransferFailed as err:
        return _error(err)
    headers = {
        "Content-Disposition": 'attachment; filename="ha-mcp-settings.json"',
        "Cache-Control": "no-store",
    }
    if "tools" not in bundle["entries"] and _without_credentials(server):
        headers[SKIPPED_HEADER] = "file_permissions_unreachable"
    return Response(
        _encode(bundle),
        media_type="application/json",
        headers=headers,
    )


def _without_app_options(settings: dict[str, Any]) -> dict[str, Any]:
    """``settings`` minus what the app (add-on) keeps in Supervisor instead."""
    if not is_running_in_addon():
        return settings
    trimmed = dict(settings)
    for section in _APP_SECTIONS:
        names = transfer.app_option_fields(section)
        trimmed[section] = {
            k: v for k, v in (settings[section] or {}).items() if k not in names
        }
    return trimmed


async def _restore_files(
    settings: dict[str, Any], limits: ImportLimits | None, sections: frozenset[str]
) -> transfer.ServerSettingsChanges | None:
    restore = partial(transfer.restore_server_settings, sections=sections)
    if limits is not None:
        # The app's Supervisor options are checked where they are posted.
        restore = partial(
            restore,
            keep=limits.keep,
            allow=lambda old, new: limits.allow(
                _without_app_options(old), _without_app_options(new)
            ),
        )
    try:
        return await asyncio.to_thread(restore, get_data_dir(), settings)
    except transfer.ChangeRefused as err:
        raise TransferFailed("access_required", 403) from err
    except transfer.DecisionPinRequired as err:
        raise TransferFailed("decision_pin_required", 400) from err
    except transfer.LocalSettingsUnusable as err:
        raise TransferFailed("invalid_server_settings", 400) from err
    except (OSError, ValueError) as err:
        # Only the system's wording: the full message can name an operator's path.
        detail = (err.strerror or "") if isinstance(err, OSError) else ""
        if transfer.INCOMPLETE_ROLLBACK_NOTE in getattr(err, "__notes__", ()):
            raise TransferFailed("rollback_incomplete", 500, detail) from err
        if isinstance(err, OSError):
            raise TransferFailed("restore_failed", 500, detail) from err
        raise TransferFailed("invalid_backup", 400) from err


async def _write_tools(
    server: HomeAssistantSmartMCPServer | None,
    current: dict[str, list[str]],
    wanted: dict[str, list[str]],
    limits: ImportLimits | None,
    written: dict[str, list[list[str]]],
) -> None:
    """Write ``wanted`` over the ``current`` lists this import read.

    ``written`` records what each write may have stored: the list sent, then
    what the component kept once it answers.
    """
    if limits and not limits.allow({"permissions": current}, {"permissions": wanted}):
        raise TransferFailed("access_required", 403)
    for name, values in wanted.items():
        _, write, key = _TOOLS_SERVICES[name]
        written[name] = [values]
        reply = await _tools_service(
            server, write, {key: values, "only_if": [current[name]]}
        )
        if reply.get("kept"):
            # Someone saved this list after the import read it.
            del written[name]
            raise TransferFailed("permissions_changed", 409)
        written[name].append(list(reply.get(key, values)))
        # The component applies what it accepts, so a refusal still wrote.
        if reply.get("rejected"):
            raise TransferFailed("invalid_backup", 400)


async def _apply_app_options(
    server: HomeAssistantSmartMCPServer | None,
    settings: dict[str, Any],
    limits: ImportLimits | None,
) -> tuple[bool, Collection[str]]:
    """Post the app-managed settings to Supervisor.

    Returns whether that needs a restart, and the names of the app's options.
    """
    if not is_running_in_addon() or server is None:
        return False, ()
    live = await _app_options(server, "restore_failed")
    # A switch saved on the Configuration page may not have reached this process.
    _supervisor._apply_live_fields(live)
    # Only values the file states: an app export states every app option,
    # and another installation's file states only its overrides.
    changes = {
        name: values[name]
        for section in _APP_SECTIONS
        for values in [settings.get(section) or {}]
        for name in transfer.app_option_fields(section)
        if name in live
        and name in values
        and live[name] != values[name]
        and name not in (limits.keep.get(section, ()) if limits else ())
    }
    if not changes:
        return False, live
    if limits:
        old = {
            s: {k: live.get(k) for k in transfer.app_option_fields(s)}
            for s in _APP_SECTIONS
        }
        new = {
            s: {**old[s], **{k: v for k, v in changes.items() if k in old[s]}}
            for s in _APP_SECTIONS
        }
        if not limits.allow(old, new):
            raise TransferFailed("access_required", 403)
    ok, err = await _supervisor._supervisor_merge_and_post_options(
        server.settings.verify_ssl, changes
    )
    if not ok:
        detail = err.message if err else ""
        logger.warning(
            "Settings import could not update the app options (%s): %s",
            err.kind if err else "unknown",
            detail,
        )
        raise TransferFailed("restore_failed", 500, detail)
    return not LIVE_FEATURE_FIELDS.issuperset(changes), live


async def _undo(
    server: HomeAssistantSmartMCPServer | None,
    changes: list[transfer.ServerSettingsChanges],
    tools: dict[str, list[str]] | None,
    written: dict[str, list[list[str]]],
) -> bool:
    """Put back this import's writes; False when any undo failed.

    A permission someone saved after this import wrote it is kept.
    """
    complete = True
    for name, values in (tools or {}).items():
        if name not in written:
            continue
        _, write, key = _TOOLS_SERVICES[name]
        only_if = [*written[name], values]
        try:
            reply = await _tools_service(
                server, write, {key: values, "only_if": only_if}
            )
            if reply.get("kept") and len(written[name]) == 1:
                logger.error(
                    "Settings import could not undo %s: its write got no reply "
                    "and the value is not one this import knows",
                    name,
                )
                complete = False
            elif reply.get("kept"):
                logger.warning("Kept %s because it changed during the import", name)
            elif reply.get("rejected") or list(reply.get(key, values)) != values:
                # A directory that no longer passes the component's checks.
                logger.error("Settings import could not fully restore %s", name)
                complete = False
        except Exception:
            logger.exception("Settings import could not undo %s", name)
            complete = False
    for change in reversed(changes):
        try:
            await asyncio.to_thread(
                transfer.rollback_server_settings, get_data_dir(), change
            )
        except transfer.ServerSettingsRollbackIncomplete:
            complete = False
    return complete


@dataclass(frozen=True)
class ImportLimits:
    """What an import may change, decided against the state it replaces.

    ``keep`` names, per section, settings that keep this server's values;
    ``allow`` sees the replaced and resulting ``policy``, ``visibility``,
    ``features``, ``backup`` and File & YAML Tools ``permissions`` and may
    refuse.
    """

    keep: Mapping[str, Collection[str]]
    allow: Callable[[dict[str, Any], dict[str, Any]], bool]


async def import_bundle(
    server: HomeAssistantSmartMCPServer | None,
    bundle: Any,
    limits: ImportLimits | None = None,
) -> dict[str, Any]:
    """Apply an export's settings and permissions; roll everything back on failure."""
    try:
        backup = transfer.read_backup(bundle)
    except transfer.IncompatibleVersion as err:
        raise TransferFailed("incompatible_version", 400) from err
    except ValueError as err:
        raise TransferFailed("invalid_backup", 400) from err
    # Cancelling the request must not leave half an import: the transaction
    # finishes (or rolls back) first.
    task = asyncio.ensure_future(_import_transaction(server, backup, limits))
    _RUNNING.add(task)
    task.add_done_callback(_RUNNING.discard)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # An anyio cancel scope (how MCP cancels a call) re-cancels every await.
        with anyio.CancelScope(shield=True):
            await asyncio.wait({task})
        raise


def _needs_restart(
    change: transfer.DocumentChange, app_options: Collection[str]
) -> bool:
    """Whether the running server reads what changed only at start-up.

    The app reads ``app_options`` from its options, not from the file.
    """
    if change.key != "features":
        return change.key == "tools"
    old, new = change.previous or {}, change.written or {}
    names = (old.keys() | new.keys()) - LIVE_FEATURE_FIELDS - set(app_options)
    return any(old.get(name) != new.get(name) for name in names)


async def _import_transaction(
    server: HomeAssistantSmartMCPServer | None,
    backup: transfer.Backup,
    limits: ImportLimits | None,
) -> dict[str, Any]:
    skipped = ["connection"] if backup.has_connection else []
    written: dict[str, list[list[str]]] = {}
    async with get_config_write_lock():
        changes: list[transfer.ServerSettingsChanges] = []
        tools = None
        try:
            restored = await _restore_files(
                backup.server_settings, limits, transfer.OTHER_SECTIONS
            )
            changes += [restored] if restored else []
            if backup.tools is not None:
                # Recorded before the first write so any failure can undo it.
                try:
                    tools = await _read_tools(server, "restore_failed")
                except _PermissionsUnreachable:
                    skipped.append("file_permissions_unreachable")
                else:
                    if tools is None:
                        skipped.append("file_permissions")
                    else:
                        await _write_tools(server, tools, backup.tools, limits, written)
            restored = await _restore_files(
                backup.server_settings, limits, transfer.GATE_SECTIONS
            )
            changes += [restored] if restored else []
            # Last, because an undo cannot take these back.
            restart, app_options = await _apply_app_options(
                server, backup.server_settings, limits
            )
        except Exception as err:
            if isinstance(err, TransferFailed):
                logger.info("Settings import refused (%s)", err.code)
                failure = err
            else:
                logger.exception("Settings import failed")
                failure = TransferFailed("restore_failed", 500, _reason(err))
            if not await _undo(server, changes, tools, written):
                failure = TransferFailed(
                    "rollback_incomplete", failure.status, failure.detail
                )
            raise failure from err
    reset_global_settings()
    return {
        "success": True,
        "restart_required": restart
        or any(_needs_restart(d, app_options) for c in changes for d in c.documents),
        "restart": "server",
        "skipped": skipped,
    }


async def _import(
    server: HomeAssistantSmartMCPServer | None, request: Request
) -> JSONResponse:
    try:
        result = await import_bundle(server, await _read_body(request))
    except TransferFailed as err:
        return _error(err)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


def build_transfer_handlers(
    server: HomeAssistantSmartMCPServer | None,
) -> dict[str, Any]:
    """Construct the settings export and import route handlers."""

    async def export_settings(request: Request) -> Response:
        return await _export(server, request)

    async def import_settings(request: Request) -> JSONResponse:
        return await _import(server, request)

    return {"export_settings": export_settings, "import_settings": import_settings}
