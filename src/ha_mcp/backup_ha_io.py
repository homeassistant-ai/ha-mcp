"""Home Assistant reads and writes the backup domain modules share.

Each goes over the client the capture or restore was given. A refused or
degraded reply raises, so a broken read is never taken for a missing item.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

from .backup_manager import BackupReadError, BackupRestoreError
from .client.rest_client import (
    HomeAssistantAuthError,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from .errors import get_error_code
from .tools.helpers import get_connected_ws_client

logger = logging.getLogger(__name__)


async def rest_get_or_none(client: Any, path: str) -> Any:
    """Fetch via the client's internal ``_request``; return None on 404.

    The client doesn't expose a public ``get(path)`` — the convention is
    to call the typed wrappers (``get_automation_config``,
    ``get_states``, etc.) which internally call ``_request``. Domains
    without a typed wrapper use this helper. Narrow exception handling
    catches expected REST/transport failures; programming errors (e.g.
    ``AttributeError`` from a typo in the path) propagate.
    """
    try:
        return await client._request("GET", path)
    except HomeAssistantError as err:
        if getattr(err, "status_code", None) == 404:
            return None
        raise


async def rest_post(client: Any, path: str, payload: Any) -> Any:
    """POST via the client's internal ``_request`` helper."""
    return await client._request("POST", path, json=payload)


async def ws_send(client: Any, message: Mapping[str, Any]) -> Any:
    """Send a WS command using the same lazy-connect pattern as other tools.

    Builds a one-shot WS client each call. Latency is acceptable because
    captures are off the critical path (the wrapped write runs regardless)
    and are throttled per-entity by default.
    """
    ws_client, error = await get_connected_ws_client(
        client.base_url, client.token, verify_ssl=client.verify_ssl
    )
    if error or ws_client is None:
        # ``error`` is get_connected_ws_client's nested envelope; the flat
        # ``error["message"]`` read is a defensive fallback.
        if isinstance(error, dict):
            err_obj = error.get("error", error)
            msg = (
                err_obj.get("message") if isinstance(err_obj, dict) else None
            ) or error.get("message", "WS connect failed")
        else:
            msg = "WS connect failed"
        # Typed so ``_CAPTURE_TRANSIENT_ERRORS`` catches it (a bare ``RuntimeError``
        # would break the best-effort write); a rejected token reports AUTH_*.
        auth = str(get_error_code(error or {})).startswith("AUTH_")
        raise (HomeAssistantAuthError if auth else HomeAssistantConnectionError)(msg)
    try:
        fields = {key: value for key, value in message.items() if key != "type"}
        envelope = await ws_client.send_command(message["type"], **fields)
    finally:
        # Best-effort close: narrow to transport/network errors; let
        # other exceptions propagate so they show up in logs rather
        # than getting silently swallowed during cleanup.
        try:
            await ws_client.disconnect()
        except (TimeoutError, OSError, ConnectionError) as err:
            logger.debug(
                "Auto-backup: ws disconnect failed (transport-level): %s: %s",
                type(err).__name__,
                err,
            )
    # ``send_command`` returns ``{"success": True, "result": <inner>}``
    # — unwrap so fetch / restore handlers downstream see the inner
    # shape directly (a list for the registry ``<type>/list`` calls, a dict
    # for others such as ``todo/item/list``). Without the unwrap the
    # ``require_list`` checks in every fetch handler would see the
    # envelope as a non-list and raise a spurious degraded-fetch error.
    if isinstance(envelope, dict) and "result" in envelope:
        return envelope["result"]
    return envelope


def require_list(value: Any, endpoint: str) -> list[Any]:
    """Return ``value`` if it's a list, else raise.

    The WS registry-list fetchers below distinguish two cases that used
    to both collapse to ``None`` (which the diff/capture callers read as
    "entity missing"): a genuine miss (entity not in the list) stays
    ``None``, but an unexpected non-list envelope — a degraded response
    from an auth-scope change or API drift — raises instead. The raise
    funnels through the diff tool's ``exception_to_structured_error`` and
    the capture pipeline's ``_CAPTURE_TRANSIENT_ERRORS`` warning, so a
    broken fetch is never reported as a confident ``entity_missing``.
    """
    if not isinstance(value, list):
        raise HomeAssistantError(
            f"Expected a list from {endpoint!r}, got {type(value).__name__}"
        )
    return value


def require_dict(value: Any, endpoint: str) -> dict[str, Any]:
    """Return ``value`` if it's a dict, else raise.

    Dict-shaped counterpart to :func:`require_list` for replies and rows
    that are dicts. A non-dict body is a degraded/malformed reply
    (auth-scope change, API drift), not a genuine miss. Raising funnels it
    through the diff tool's ``exception_to_structured_error`` and the
    capture pipeline's ``_CAPTURE_TRANSIENT_ERRORS`` warning, instead of
    collapsing to ``None`` — which callers read as ``entity_missing``.
    """
    if not isinstance(value, dict):
        raise HomeAssistantError(
            f"Expected a dict from {endpoint!r}, got {type(value).__name__}"
        )
    return value


async def entity_registry_rows(client: Any) -> list[dict[str, Any]]:
    """Read the native registry, refusing partial or malformed identity data."""
    rows = require_list(
        await ws_send(client, {"type": "config/entity_registry/list"}),
        "entity registry",
    )
    seen: set[str] = set()
    result = []
    for raw_row in rows:
        row = require_dict(raw_row, "entity registry row")
        entity_id = row.get("entity_id")
        if not isinstance(entity_id, str) or "." not in entity_id or entity_id in seen:
            raise BackupReadError(
                "Entity registry has ambiguous identities", "ambiguous_registry"
            )
        seen.add(entity_id)
        result.append(row)
    return result


async def check_entity_collision(
    client: Any, target: str, *, owned_entry_id: str | None = None
) -> None:
    """Check both registered and state-only occupants; never take another ID."""
    registry = await entity_registry_rows(client)
    owned_ids = {
        row["entity_id"]
        for row in registry
        if owned_entry_id is not None and row.get("config_entry_id") == owned_entry_id
    }
    states = require_list(await client.get_states(), "entity states")
    state_ids = {require_dict(row, "entity state").get("entity_id") for row in states}
    occupied = {row["entity_id"] for row in registry} | state_ids
    if target in occupied and target not in owned_ids:
        raise BackupRestoreError(
            f"The saved entity ID {target} is occupied; it will not be overwritten",
            reason="entity_id_collision",
            conflicting_entity_id=target,
        )
