"""Auto-backup handlers for integration config entries.

A snapshot holds the entry's Core row, its enabled state and, read through the
ha_mcp_tools component, its options. Options are kept only when the component
could scrub them and they hold no redaction placeholder; otherwise
``options_unavailable`` says why. ``entry.data`` (credentials) is never read,
and neither are subentries: ha_set_integration does not edit them, and Core
has no API to put a subentry's data back under a deleted entry.

A restore refuses a deleted entry rather than sending Core a command for an
entry it no longer has. Otherwise it enables the entry first when the snapshot
was enabled, so the options go back to a loaded entry, puts back options that
differ as Core stored them (``backup_stored_config``) and reads them back, then
applies the enabled state. Options it cannot put back (the snapshot has none, or
empty ones that only the options flow could restore, which cannot produce them)
fail the restore after the enabled state is set.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, nullcontext
from functools import partial
from typing import Any, Literal

from .backup_diff import json_equal
from .backup_engine.base import BackupManagerBase
from .backup_engine.errors import BackupRestoreError
from .backup_engine.handlers import DomainHandler
from .backup_flow_restore import apply_and_verify, verify_readback
from .backup_ha_io import require_list, ws_send
from .backup_stored_config import put_back, stored_version, without_stored
from .client.rest_client import HomeAssistantError
from .redaction import placeholder_option_keys
from .tools import component_config_entries
from .tools.component_api import component_supports, get_component_caps
from .tools.config_entry_flow import (
    ImpliedAnswers,
    is_component_domain,
    restore_config_entry_options,
)
from .tools.no_component import no_component_only


async def fetch_integration(client: Any, entity_id: str) -> Any:
    read = await component_config_entries.fetch_config_entries(
        client, entry_id=entity_id, include_version=True
    )
    if read is None:
        return await _core_integration(client, entity_id)
    if not read.rows:
        return None
    row = {key: value for key, value in read.rows[0].items() if key != "subentries"}
    row["stored"] = {key: row.pop(key) for key in ("version", "minor_version")}
    options = row.pop("options", None)
    if not isinstance(options, dict):
        row["options_unavailable"] = "options_missing"
    elif read.secret_scrub_degraded:
        row["options_unavailable"] = "secret_scrub_degraded"
    elif placeholder_option_keys(options):
        row["options_unavailable"] = "redacted_options"
    else:
        row["options"] = options
    return row


@no_component_only
async def _core_integration(client: Any, entity_id: str) -> Any:
    """Core's row of the entry, without its options."""
    # An installed component whose command failed is not a missing one.
    caps = await get_component_caps(client)
    why = (
        "component_read_failed" if component_supports(caps) else "component_unavailable"
    )
    items = require_list(
        await ws_send(client, {"type": "config_entries/get"}),
        "config_entries/get",
    )
    for item in items:
        if item.get("entry_id") == entity_id:
            return {**item, "options_unavailable": why}
    return None


async def _read_options(client: Any, entry_id: str) -> Any:
    # Options the component can no longer read safely leave the restore
    # unverified rather than failing it as a mismatch.
    row = await fetch_integration(client, entry_id)
    if row is not None and "options" not in row:
        raise HomeAssistantError(f"options unreadable: {row['options_unavailable']}")
    return row


async def _set_disabled_by(client: Any, entry_id: str, disabled_by: Any) -> Any:
    return await ws_send(
        client,
        {
            "type": "config_entries/disable",
            "entry_id": entry_id,
            "disabled_by": disabled_by,
        },
    )


async def _current(client: Any, entity_id: str, config: Any) -> dict[str, Any]:
    """The entry as it is now; raises when the snapshot cannot be restored to it."""
    current: dict[str, Any] | None = await fetch_integration(client, entity_id)
    if current is None:
        raise BackupRestoreError(
            f"Config entry {entity_id} ({config.get('domain')}) no longer exists. "
            "An integration snapshot holds only the entry's metadata, options and "
            "enabled state, so it cannot recreate a deleted entry. Nothing was "
            "changed; add the integration again to recover it.",
            reason="entry_deleted",
            suggestions=[
                (
                    "Add it again with ha_set_integration, or have the user add it in "
                    "the HA UI when it needs their credentials."
                )
            ],
        )
    options = config.get("options")
    if "options" in config and not isinstance(options, dict):
        raise BackupRestoreError(
            "The integration snapshot's options are not an object. Nothing was "
            "changed.",
            reason="invalid_snapshot",
        )
    if options is not None and "options" not in current:
        raise BackupRestoreError(
            f"The current options of config entry {entity_id} cannot be read "
            f"({current.get('options_unavailable')}), so the snapshot's options "
            "cannot be checked against them. Nothing was changed.",
            reason="options_unreadable",
        )
    return current


async def restore_integration(client: Any, entity_id: str, config: Any) -> Any:
    current = await _current(client, entity_id, config)
    options = config.get("options")
    not_restored = _options_not_held(config)
    warnings: list[str] = []
    disabled_by = None if config.get("disabled_by") is None else "user"
    enable_first = disabled_by is None and current.get("disabled_by") is not None
    if enable_first:
        result = await _set_disabled_by(client, entity_id, None)
    if (
        not_restored is None
        and options is not None
        and not json_equal(options, current["options"])
    ):
        try:
            restored = await _restore_options(client, entity_id, config, current)
        except BackupRestoreError as err:
            if not enable_first:
                raise
            raise _enabled_then_failed(entity_id, err) from err
        if restored is None:
            not_restored = _EMPTY_OPTIONS
        elif disabled_by is None:
            warnings = restored.get("warnings", [])
    if not enable_first:
        result = await _set_disabled_by(client, entity_id, disabled_by)
    if not_restored is not None:
        verification_status, why = not_restored
        raise BackupRestoreError(
            f"The enabled state of config entry {entity_id} was restored, but "
            f"its options were not: {why}.",
            apply_status="applied",
            verification_status=verification_status,
            reason="options_not_restored",
        )
    return {**result, "warnings": warnings} if warnings else result


def _enabled_then_failed(entity_id: str, err: BackupRestoreError) -> BackupRestoreError:
    """``err`` from the options restore of an entry the restore enabled first."""
    if err.outcome["apply_status"] != "not_applied":
        detail = f"then its options restore failed: {err}"
    elif err.outcome.get("reason"):
        detail = f"but its options were not restored: {err}"
    else:
        detail = "but its options were not restored: the restore was refused"
    failed: BackupRestoreError = BackupRestoreError(
        f"Config entry {entity_id} was enabled, {detail}",
        # The enable applied; the options restore keeps its own status.
        **{
            **err.outcome,
            "apply_status": "applied",
            "options_apply_status": err.outcome["apply_status"],
        },
    )
    return failed


# ``(verification_status, why)`` for options a restore cannot put back.
type _NotRestored = tuple[Literal["unavailable", "mismatched"], str]
_EMPTY_OPTIONS: _NotRestored = (
    "mismatched",
    "the snapshot's are empty, which an options flow cannot produce",
)


def _options_not_held(config: Any) -> _NotRestored | None:
    if "options_unavailable" in config or "options" not in config:
        why = config.get("options_unavailable", "taken before options were captured")
        return ("unavailable", f"the snapshot holds none ({why})")
    return None


async def _restore_options(
    client: Any, entity_id: str, config: Any, current: dict[str, Any]
) -> dict[str, Any] | None:
    """The options as Core stored them, or through the options flow when the
    snapshot records no version or one the entry has moved on from; ``None``,
    with nothing changed, for empty ones that flow cannot produce."""
    options = config["options"]
    label = f"{config.get('domain')} integration"
    version = stored_version(config)
    verify = partial(
        verify_readback,
        partial(_read_options, client, entity_id),
        {"options": options},
        ("options",),
    )
    # Another domain's entry and HA-MCP's own are the options flow's to refuse.
    same_domain = current["domain"] == config.get("domain")
    if version and same_domain and not is_component_domain(current["domain"]):
        fields = {"entry_id": entity_id, "options": options, **version}
        restored = await put_back(
            client, label, "stored_options_restore", fields, verify
        )
        if restored is not None:
            return restored
    if not options:
        return None
    implied: ImpliedAnswers = {}
    result: dict[str, Any] = await apply_and_verify(
        label,
        partial(
            restore_config_entry_options,
            client,
            entity_id,
            options,
            expected_domain=config.get("domain"),
            fixed_options=current["options"],
            implied=implied,
        ),
        partial(verify, implied=implied),
    )
    return result


def _write_guard(
    manager: BackupManagerBase, client: Any, entity_id: str
) -> AbstractAsyncContextManager[None]:
    """The entry's guard, which the restore's options flow holds as well. A
    removal can name the entry by an entity_id, which it resolves itself."""
    if client is None or "." in entity_id:
        return nullcontext()
    return manager.config_entry_write_guard(entity_id)


HANDLER = DomainHandler(
    "integration",
    fetch_integration,
    restore_integration,
    write_guard=_write_guard,
    restore_guard=lambda manager, _client, data: manager.config_entry_write_guard(
        data["entity_id"]
    ),
    forces_safety_backup=True,
    compare=without_stored,
)
