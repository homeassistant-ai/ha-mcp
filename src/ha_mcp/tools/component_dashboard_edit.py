"""Dashboard writes through the component, with no retry after a sent command."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Annotated, Any, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import HomeAssistantCommandError, HomeAssistantCommandNotSent
from ..client.websocket_client import get_websocket_client
from ..config import get_global_settings
from .component_advice import raise_component_unusable
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .dashboard_edit_errors import (
    raise_dashboard_edit_error,
    raise_dashboard_edit_unsent,
)

WS_DASHBOARD_EDIT = "ha_mcp_tools/dashboard_edit"
WS_DASHBOARD_VIEW_EDIT = "ha_mcp_tools/dashboard_view_edit"
_LOGGER = logging.getLogger(__name__)

TakeControlParam = Annotated[
    bool,
    Field(
        description="An edit that drops a strategy dashboard's strategy: "
        "True once the user accepted the notice Home Assistant returned."
    ),
]
CardCheckHoldParam = Annotated[
    int | None,
    Field(
        description="Minutes the card checker stays loaded for your next edit "
        "(default 1). Raise it before a longer pause; 0 frees its memory with "
        "this save.",
        ge=0,
        le=60,
    ),
]


@dataclass(frozen=True)
class DashboardEditOptions:
    """What the component's edit takes besides the config: ``take_control`` lets
    a config without a strategy replace a strategy dashboard's, which it
    otherwise refuses with the frontend's own "Take control" notice;
    ``card_check_hold_minutes`` is how long it keeps its card checker loaded."""

    take_control: bool = False
    card_check_hold_minutes: int | None = None

    def fields(self) -> dict[str, Any]:
        """The command's fields for what differs from its defaults, the user's
        ``dashboard_card_check`` setting included."""
        fields: dict[str, Any] = {}
        if not get_global_settings().dashboard_card_check:
            fields["check_cards"] = False
        if self.take_control:
            fields["take_control"] = True
        if self.card_check_hold_minutes is not None:
            fields["card_check_hold_minutes"] = self.card_check_hold_minutes
        return fields


def _invalid_success_fields(result: dict[str, Any]) -> list[str]:
    """Identify invalid consumed fields without copying dashboard values into logs."""
    verified = result.get("post_write_verified")
    config_hash = result.get("config_hash")
    size = result.get("previous_config_size")
    warnings = result.get("warnings", [])
    checks = {
        "success": result.get("success") is True,
        "config": isinstance(result.get("config"), dict),
        "config_hash": "config_hash" in result
        and (isinstance(config_hash, str) if verified else config_hash is None),
        "post_write_verified": isinstance(verified, bool),
        "write_committed": isinstance(result.get("write_committed"), bool),
        "previous_config_size": isinstance(size, int)
        and not isinstance(size, bool)
        and size >= 0,
        "warnings": isinstance(warnings, list)
        and all(isinstance(warning, str) for warning in warnings),
        "unchanged": isinstance(result.get("unchanged", False), bool),
    }
    return [name for name, valid in checks.items() if not valid]


def _raise_malformed_reply(
    url_path: str | None, action: str, fields: list[str]
) -> NoReturn:
    """Diagnose protocol skew without logging the config, templates, or card values."""
    details = ", ".join(fields)
    _LOGGER.warning("Malformed dashboard_edit response; invalid fields: %s", details)
    raise_dashboard_edit_error(
        url_path,
        "write_outcome_unknown",
        f"Malformed response fields: {details}",
        None,
        action,
    )


def _validate_edit_result(
    raw: Any, url_path: str | None, action: str, *, hash_supplied: bool = False
) -> dict[str, Any]:
    """An incomplete response cannot establish whether the write happened."""
    if not isinstance(raw, dict):
        _raise_malformed_reply(url_path, action, ["envelope"])

    result = raw.get("result")
    if not isinstance(result, dict):
        _raise_malformed_reply(url_path, action, ["result"])
    if result.get("success") is False:
        error = result.get("error")
        if not isinstance(error, dict) or not isinstance(error.get("code"), str):
            _raise_malformed_reply(url_path, action, ["error.code"])
        committed = result.get("write_committed")
        if committed is not False and committed is not None:
            _raise_malformed_reply(url_path, action, ["write_committed"])
        raise_dashboard_edit_error(
            url_path,
            error["code"],
            str(error.get("message", error["code"])),
            committed,
            action,
            hash_supplied=hash_supplied,
        )
    invalid_fields = _invalid_success_fields(result)
    if invalid_fields:
        _raise_malformed_reply(url_path, action, invalid_fields)
    return result


def _handle_command_failure(
    exc: BaseException, client: Any, url_path: str | None, action: str
) -> None:
    """Return for a missing command, which the caller hands to
    ``component_failed``; every other failure ends the edit here."""
    if isinstance(exc, HomeAssistantCommandNotSent):
        raise_dashboard_edit_error(url_path, "write_not_sent", str(exc), False, action)
    if isinstance(exc, Exception) and is_unknown_command(exc):
        invalidate_caps(client)
        return
    # Core's schema/admin gates reject these before this command's prep runs.
    # Other command errors can originate after dispatch and remain ambiguous.
    if isinstance(exc, HomeAssistantCommandError) and exc.code in {
        "unauthorized",
        "invalid_format",
    }:
        raise_dashboard_edit_error(url_path, exc.code, str(exc), False, action)
    _LOGGER.warning("Dashboard edit command failed after dispatch", exc_info=exc)
    raise_dashboard_edit_error(
        url_path,
        "write_outcome_unknown",
        str(exc) or "Dashboard edit interrupted before its response was received",
        None,
        action,
    )


async def edit_dashboard_via_component(
    client: Any,
    url_path: str | None,
    *,
    action: str = "set",
    expected_hash: str | None = None,
    config: dict[str, Any] | None = None,
    patch: list[dict[str, Any]] | None = None,
    options: DashboardEditOptions = DashboardEditOptions(),
) -> dict[str, Any] | None:
    """Return an authoritative edit result, or None when no component answers.

    ``action`` labels local error responses only; it is not a command argument.
    """
    kwargs: dict[str, Any] = {"url_path": url_path, **options.fields()}
    if expected_hash is not None:
        kwargs["expected_hash"] = expected_hash
    if config is not None:
        kwargs["config"] = config
    if patch is not None:
        kwargs["patch"] = patch
    raw = await _send_write(client, WS_DASHBOARD_EDIT, kwargs, url_path, action)
    if raw is None:
        return None
    return _validate_edit_result(
        raw, url_path, action, hash_supplied=expected_hash is not None
    )


async def edit_view_via_component(
    client: Any,
    url_path: str,
    action: str,
    args: dict[str, Any],
    options: DashboardEditOptions = DashboardEditOptions(),
) -> dict[str, Any]:
    """Core's answer to a view ``save`` or ``delete`` with the saved dashboard
    read back beside it. Core's refusal is raised in its own words."""
    label = f"{action}_view"
    raw = await _send_write(
        client,
        WS_DASHBOARD_VIEW_EDIT,
        {"action": action, "args": args, **options.fields()},
        url_path,
        label,
    )
    if raw is None:
        raise_component_unusable(
            await get_component_caps(client), "one view cannot be edited on its own"
        )
    result = raw.get("result") if isinstance(raw, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
        _raise_malformed_reply(url_path, label, ["result"])
    if not result["ok"]:
        error, committed = result["error"], result["write_committed"]
        if committed is None:
            reason = "write_outcome_unknown"
        else:
            reason = "core_refused" if result["offered"] else "view_tools_missing"
        said = error.get("error_text") or error["error"]
        raise_dashboard_edit_error(url_path, reason, said, committed, label)
    return result


async def _send_write(
    client: Any,
    command: str,
    kwargs: dict[str, Any],
    url_path: str | None,
    action: str,
) -> Any:
    """The raw reply to one write command, or None when no component answers.

    An outdated component or HA's definitive unknown_command is the tool's error
    (``component_failed``), and None only with ``legacy_component_fallback`` on.
    Never use the REST client's retrying WebSocket bridge for a native write.
    """
    # Clients without connection credentials cannot probe the component.
    if not getattr(client, "base_url", None) or not getattr(client, "token", None):
        return None
    try:
        caps = await get_component_caps(client, strict=True)
        if not component_supports(caps):
            return None
        ws = await get_websocket_client(
            url=client.base_url,
            token=client.token,
            verify_ssl=getattr(client, "verify_ssl", None),
        )
    except ToolError:
        raise
    except Exception as exc:
        _LOGGER.warning(
            "Unable to prepare the dashboard edit connection", exc_info=True
        )
        raise_dashboard_edit_unsent(exc, url_path, action, "load_failed")

    try:
        return await ws.send_command(command, **kwargs)
    except (asyncio.CancelledError, Exception) as exc:  # noqa: BLE001
        # Pre-dispatch cancellation still propagates; after dispatch it cannot
        # establish whether Core saved unless an explicit rejection says so.
        _handle_command_failure(exc, client, url_path, action)
        component_failed(command, f"refused: {exc!r}", exc)
        return None
