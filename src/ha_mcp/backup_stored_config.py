"""Restores that put back what Core stored, instead of answering a form with it.

A form's fields are the integration's own business and need not match what it
stores, so a snapshot that records the version its options or data were stored
under (``stored``) goes back whole through the component's ``stored_config``
commands, and Core migrates an older version itself. The forms
(``backup_flow_restore``) are left for a snapshot without that record, taken by
an older ha-mcp, and for one whose version Core cannot migrate without the
entry's credentials, which no backup holds.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from .backup_flow_restore import apply_and_verify, log_flow_failure
from .backup_ha_io import require_dict, ws_send
from .backup_manager import _CAPTURE_TRANSIENT_ERRORS
from .client.rest_client import HomeAssistantAuthError, HomeAssistantCommandNotSent
from .tools.config_entry_flow import CreationFlowError, OptionsFlowError

type Verdict = Literal["matched", "mismatched", "unavailable"]


class _VersionChanged(Exception):
    """The entry moved to a version the component does not restore to."""


def stored_version(config: dict[str, Any]) -> dict[str, int] | None:
    """The config-entry version a snapshot records; ``None`` for an older one."""
    stored = config.get("stored")
    if not isinstance(stored, dict):
        return None
    version = {key: stored.get(key) for key in ("version", "minor_version")}
    return version if all(isinstance(v, int) for v in version.values()) else None  # type: ignore[return-value]


async def without_stored(_client: Any, data: dict[str, Any], current: Any) -> Any:
    """``current`` as a diff compares it: ``stored`` serves only the restore, and
    an older snapshot has none."""
    for config in (data["config"], current):
        if isinstance(config, dict):
            config.pop("stored", None)
    return current


async def _send(
    client: Any,
    command: str,
    fields: dict[str, Any],
    entry_id: str,
    error_type: type[OptionsFlowError] = OptionsFlowError,
) -> dict[str, Any]:
    """The component's reply to an applied change. Raises ``error_type`` with
    what is known about it otherwise."""
    kind = f"ha_mcp_tools/{command}"
    try:
        reply = require_dict(await ws_send(client, {"type": kind, **fields}), kind)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure(command, err)
        unsent = isinstance(err, HomeAssistantAuthError | HomeAssistantCommandNotSent)
        raise error_type(
            "The restore was refused before application"
            if unsent
            else "The restore got no usable reply; it may have been applied",
            apply_status="not_applied" if unsent else "unknown",
            entry_id=entry_id,
        ) from err
    if reply.get("applied"):
        return reply
    if reply.get("refused") == "version_changed":
        raise _VersionChanged
    if reply.get("refused") == "migration_failed":
        raise error_type(
            "", apply_status="not_applied", entry_id=entry_id, reason="migration_failed"
        )
    raise error_type(
        "The restore was refused before application",
        apply_status="not_applied",
        entry_id=entry_id,
    )


async def put_back(
    client: Any,
    label: str,
    command: str,
    fields: dict[str, Any],
    verify: Callable[[], Awaitable[Verdict]],
) -> dict[str, Any] | None:
    """Apply ``command`` to the entry ``fields`` names and confirm it by reading
    it back. ``None``, with nothing applied, when only the forms can restore it.

    Options Core migrated no longer read back as the snapshot's: the entry
    loading with them confirms those.
    """
    reply: dict[str, Any] = {}

    async def apply() -> dict[str, Any]:
        reply.update(await _send(client, command, fields, fields["entry_id"]))
        return {
            "success": True,
            "entry_id": fields["entry_id"],
            "entry_state": reply["state"],
        }

    async def check() -> Verdict:
        if reply.get("migrated"):
            return "matched" if reply["loaded"] else "mismatched"
        return await verify()

    try:
        result: dict[str, Any] = await apply_and_verify(label, apply, check)
    except _VersionChanged:
        return None
    return result


async def recreate_stored_entry(
    client: Any, helper_type: str, options: dict[str, Any], stored: dict[str, Any]
) -> dict[str, Any]:
    """Add a deleted flow helper's entry again as it was stored."""
    reply = await _send(
        client,
        "stored_entry_recreate",
        {
            "domain": helper_type,
            "title": stored["title"],
            "options": options,
            "version": stored["version"],
            "minor_version": stored["minor_version"],
        },
        "",
        CreationFlowError,
    )
    return {
        "success": True,
        "entry_id": reply["entry_id"],
        "title": stored["title"],
        "domain": helper_type,
        "entry_state": reply["state"],
        "migrated": reply["migrated"],
    }
