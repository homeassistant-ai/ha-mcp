"""Shared contract and helpers for ``ha_manage_radio`` per-radio handlers.

A handler module exposes:

- ``SUPPORTED``: ``dict[action_name, ActionSpec]`` describing every action it
  implements, used for validation, the destructive-confirm gate, and building
  actionable "unsupported action" errors.
- ``async def handle(client, action, args) -> dict``: execute one action.

Handlers send raw WebSocket commands through the REST client's
``send_websocket_message`` bridge (same path the ``ha_get_device`` enrichers
use), or call services via ``call_service`` for the operations that are
service-only (most ZHA writes, plus ``zwave_js.ping`` and ``update.install``
firmware installs).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ...errors import ErrorCode, create_error_response
from ..component_config_entries import fetch_config_entries
from ..component_devices import fetch_device_entities_via_component
from ..helpers import raise_tool_error
from ..no_component import no_component_only


@dataclass(frozen=True)
class ActionSpec:
    """Metadata for one radio action.

    summary: one-line description (surfaced in unsupported-action errors).
    destructive: requires ``confirm=True`` before it will run.
    long_running: starts an operation that completes out-of-band (inclusion,
        rebuild routes, firmware) — the result documents how to follow up.
    required: parameter names that must be present in ``args`` (or supplied as
        the top-level ``device_id``).
    """

    summary: str
    destructive: bool = False
    long_running: bool = False
    required: tuple[str, ...] = field(default_factory=tuple)


def ok(radio: str, action: str, **data: Any) -> dict[str, Any]:
    """Build the standard success envelope for a radio action."""
    return {"success": True, "radio": radio, "action": action, **data}


def require(args: dict[str, Any], spec: ActionSpec, radio: str, action: str) -> None:
    """Raise VALIDATION_INVALID_PARAMETER if any required arg is missing/empty."""
    missing = [k for k in spec.required if args.get(k) in (None, "")]
    if missing:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"{radio}/{action} requires: {', '.join(missing)}",
                context={"radio": radio, "action": action, "missing": missing},
                suggestions=[f"Pass {m} (in params or as device_id)" for m in missing],
            )
        )


async def ws_call(
    client: Any,
    ws_type: str,
    *,
    context: dict[str, Any] | None = None,
    on_error: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
    **fields: Any,
) -> Any:
    """Send a WebSocket command and return its ``result``; raise on failure.

    Mirrors the ``send_websocket_message`` usage in the ``ha_get_device``
    enrichers. Failed replies retain HA's error code, command type and caller
    context, with recovery suggestions for common failures. ``on_error`` may
    raise a command-specific error before the shared mapping runs.
    """
    message = {"type": ws_type, **{k: v for k, v in fields.items() if v is not None}}
    result = await client.send_websocket_message(message)
    if not result.get("success"):
        ha_code = result.get("error_code")
        error_context = {"ws_type": ws_type, **(context or {})}
        if ha_code is not None:
            error_context["ha_error_code"] = ha_code
        if on_error is not None:
            on_error(result, error_context)
        domain = ws_type.split("/", 1)[0]
        recovery = {
            "unauthorized": (
                ErrorCode.AUTH_INSUFFICIENT_PERMISSIONS,
                "Use a Home Assistant administrator connection for this radio command",
            ),
            "not_found": (
                ErrorCode.RESOURCE_NOT_FOUND,
                "Verify the device or config-entry ID using ha_get_device or ha_get_integration",
            ),
            "not_loaded": (
                ErrorCode.SERVICE_CALL_FAILED,
                f"Load/configure the {domain} integration and check that its driver is ready",
            ),
            "unknown_command": (
                ErrorCode.SERVICE_CALL_FAILED,
                f"Check that the {domain} integration is configured and this Home Assistant version supports the command",
            ),
        }.get(ha_code)
        error_message = result.get("error", f"WebSocket command '{ws_type}' failed")
        if ha_code == "not_loaded":
            error_message = f"The {domain} integration is not loaded: {error_message}"
        elif ha_code == "unknown_command":
            error_message = (
                f"The {domain} integration or command is unavailable: {error_message}"
            )
        raise_tool_error(
            create_error_response(
                recovery[0] if recovery else ErrorCode.SERVICE_CALL_FAILED,
                error_message,
                context=error_context,
                suggestions=[recovery[1]] if recovery else result.get("suggestions"),
            )
        )
    return result.get("result")


@no_component_only
async def _core_rows(client: Any, command: str, *, context: dict[str, Any]) -> Any:
    """Core's whole list, for the caller to filter."""
    return await ws_call(client, command, context=context)


async def resolve_entry_id(client: Any, domain: str) -> str | None:
    """Return the config entry_id for a single-instance integration ``domain``.

    Routes the domain-scoped config-entry read through the component's
    ``config_entries`` capability when available (one in-process frame filtered
    to ``domain``, instead of dumping every entry over ``config_entries/get``);
    falls back to the legacy ``config_entries/get`` WS read (underscore form; the
    slash form is rejected as "Unknown command") on capability miss / component
    error. Returns None when the integration is not configured.
    """
    read = await fetch_config_entries(client, domain=domain)
    if read is not None:
        entries = read.rows
    else:
        entries = await _core_rows(
            client, "config_entries/get", context={"domain": domain}
        )
    for entry in entries or []:
        if entry.get("domain") == domain:
            entry_id = entry.get("entry_id")
            return str(entry_id) if entry_id is not None else None
    return None


async def resolve_update_entity(
    client: Any, device_id: Any, *, platform: str | None = None
) -> str:
    """Return the device's ``update.*`` firmware entity_id from the registry.

    Filters the ``update.*`` entities tied to ``device_id``, preferring the given
    ``platform`` (e.g. "matter", "zha", "zwave_js") when a device exposes more
    than one. Raises ENTITY_NOT_FOUND when the device exposes no update entity.

    Routes the per-device entity read through the component's
    ``device_get(include_entities=True)`` when available (the device's rows in one
    in-process frame, ``config/entity_registry/list`` shape) instead of dumping the
    whole entity registry; falls back to ``config/entity_registry/list`` otherwise.
    The ``update.*`` / platform filtering stays client-side exactly as before.
    """
    entities = await fetch_device_entities_via_component(client, device_id)
    if entities is None:
        entities = await _core_rows(
            client, "config/entity_registry/list", context={"device_id": device_id}
        )
    candidates = [
        e
        for e in (entities or [])
        if e.get("device_id") == device_id
        and str(e.get("entity_id", "")).startswith("update.")
    ]
    if platform is not None:
        for entity in candidates:
            if entity.get("platform") == platform:
                return str(entity["entity_id"])
    if candidates:
        return str(candidates[0]["entity_id"])
    raise_tool_error(
        create_error_response(
            ErrorCode.ENTITY_NOT_FOUND,
            f"No update entity found for device {device_id}; no firmware update is available",
            context={"device_id": device_id},
            suggestions=[
                "Firmware updates appear only when the device exposes an update.* entity",
                "Check ha_get_device for an 'update.' entity on this device",
            ],
        )
    )
    raise AssertionError  # py/mixed-returns terminal: raise_tool_error is NoReturn


def integration_not_found(radio: str, domain: str) -> dict[str, Any]:
    """Standard degraded payload when an integration/config-entry is absent.

    For read-only actions (``network_status``) only — reporting the absent
    integration as a graceful ``success: True`` degradation is correct there.
    Write/management actions must call ``integration_required`` instead so an
    unconfigured integration surfaces as an error rather than a silent no-op.
    """
    return {
        "success": True,
        "radio": radio,
        "available": False,
        "warnings": [f"{domain} integration is not configured on this Home Assistant"],
    }


def integration_required(radio: str, domain: str) -> None:
    """Raise a ToolError when a write action's integration/config-entry is absent.

    The write-action counterpart to ``integration_not_found``: management actions
    must not report a no-op as ``success: True``, so this raises instead of
    degrading to an ``available: False`` payload.
    """
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            f"{domain} integration is not configured on this Home Assistant; "
            f"cannot run this {radio} management action.",
            context={"radio": radio, "domain": domain, "available": False},
            suggestions=[f"Install/configure the {domain} integration first"],
        )
    )


def confirm_required(radio: str, action: str) -> None:
    """Raise the ToolError for a destructive action lacking confirm=True."""
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{radio}/{action} is destructive; pass confirm=True to proceed",
            context={"radio": radio, "action": action, "destructive": True},
            suggestions=["Re-run with confirm=True once you intend the change"],
        )
    )
