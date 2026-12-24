"""Config subentry backups: the data of an integration's subentries.

A config subentry (a conversation agent or an AI task of an integration, for
example) is keyed ``<entry_id>/<subentry_id>``. Its snapshot is read through the
``ha_mcp_tools`` component, since Core lists subentries without their data, and
its restore replays the reconfigure flow, or creates the subentry again when it
is gone.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from .backup_diff import json_equal
from .backup_flow_restore import (
    apply_and_verify,
    flow_failure_reason,
    log_flow_failure,
    verify_readback,
)
from .backup_ha_io import require_dict, require_list, ws_send
from .backup_manager import (
    _CAPTURE_TRANSIENT_ERRORS,
    BackupReadError,
    BackupRestoreError,
    DomainHandler,
    Replacement,
    safe_failure_detail,
)
from .client.rest_client import HomeAssistantError
from .redaction import placeholder_option_keys
from .tools.component_api import component_supports, get_component_caps
from .tools.config_entry_flow import OptionsFlowError
from .tools.config_subentry_restore import (
    recreate_config_subentry,
    restore_config_subentry,
)


def _subentry_target(entity_id: str) -> tuple[str, str]:
    """``<entry_id>/<subentry_id>``, the id a config_subentry backup is keyed by."""
    entry_id, _, subentry_id = entity_id.partition("/")
    if not entry_id or not subentry_id:
        raise BackupReadError(
            "Config subentry backups are keyed by <entry_id>/<subentry_id>",
            "invalid_target",
        )
    return entry_id, subentry_id


def _subentry_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise BackupReadError("Config subentry data must be an object", "invalid_data")
    if placeholder_option_keys(data):
        raise BackupReadError(
            "Config subentry data contains redacted values; capture is incomplete",
            "redacted_data",
        )
    return data


async def _list_config_subentries(client: Any, entry_id: str) -> list[dict[str, Any]]:
    """The entry's subentries with their data, through the component.

    Core lists subentries without their data, so an outdated component that
    cannot return it is an error, never a partial snapshot. A parent entry
    that no longer exists is an error too, not an entry without subentries.
    """
    caps = await get_component_caps(client)
    if caps is None:
        raise BackupReadError(
            "The ha_mcp_tools component is not installed or did not answer, so "
            "subentry data cannot be read",
            "component_unavailable",
        )
    if not component_supports(caps):
        raise BackupReadError(
            "The ha_mcp_tools component is outdated, so subentry data cannot be read",
            "component_outdated",
        )
    result = require_dict(
        await ws_send(
            client,
            {
                "type": "ha_mcp_tools/config_entries",
                "entry_id": entry_id,
                "include_subentry_data": True,
            },
        ),
        "ha_mcp_tools/config_entries",
    )
    if result.get("secret_scrub_degraded"):
        raise BackupReadError(
            "Config subentry secret scrub is degraded; capture is unsafe",
            "secret_scrub_degraded",
        )
    entries = require_list(result.get("entries"), "config_entries.entries")
    if not entries:
        raise BackupReadError(
            f"Config entry {entry_id} no longer exists", "parent_entry_missing"
        )
    return [
        sub
        for entry in entries
        for sub in require_list(
            require_dict(entry, "config entry").get("subentries") or [],
            "config_entries.subentries",
        )
        if isinstance(sub, dict)
    ]


def _subentry_row(
    subentries: list[dict[str, Any]], entry_id: str, subentry_id: str
) -> dict[str, Any] | None:
    match = next((s for s in subentries if s.get("subentry_id") == subentry_id), None)
    if match is None:
        return None
    return {
        "entry_id": entry_id,
        "subentry_id": subentry_id,
        "subentry_type": match.get("subentry_type"),
        "title": match.get("title"),
        "data": _subentry_data(match.get("data")),
    }


async def _fetch_config_subentry(client: Any, entity_id: str) -> Any:
    """Read a config subentry's data through the component."""
    entry_id, subentry_id = _subentry_target(entity_id)
    subentries = await _list_config_subentries(client, entry_id)
    return _subentry_row(subentries, entry_id, subentry_id)


async def _put_title_back(
    client: Any, target: str, snapshot: dict[str, Any], data: dict[str, Any]
) -> None:
    """Rename the restored subentry when no form of its flow took the title.

    Only once its data is in place: a flow that saved nothing must not leave
    the title changed. A failure is left to the readback, which reports it.
    """
    title = snapshot.get("title")
    try:
        row = await _fetch_config_subentry(client, target)
        if (
            row is None
            or not isinstance(title, str)
            or row["title"] == title
            or not json_equal(row["data"], data)
        ):
            return
        await ws_send(
            client,
            {
                "type": "config_entries/subentries/update",
                "entry_id": row["entry_id"],
                "subentry_id": row["subentry_id"],
                "title": title,
            },
        )
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("subentry_title", err)


async def _restore_config_subentry(
    client: Any, entity_id: str, config: Any, replacement: Replacement | None = None
) -> Any:
    """Restore a subentry's data through its reconfigure flow, or create it again.

    ``replacement`` is given when the subentry was absent at the restore's
    safety capture, so one that exists now has no backup and is not edited.

    A snapshot field none of the reconfigure forms offers must still match the
    stored one. When Home Assistant marks the last form (``last_step``) that
    is checked before anything is submitted; otherwise the forms are applied
    and the readback reports the mismatch.
    """
    try:
        entry_id, subentry_id = _subentry_target(entity_id)
        snapshot = require_dict(config, "config subentry snapshot")
        if (snapshot.get("entry_id"), snapshot.get("subentry_id")) != (
            entry_id,
            subentry_id,
        ) or not isinstance(snapshot.get("subentry_type"), str):
            raise BackupReadError(
                "snapshot does not match its target", "target_mismatch"
            )
        data = _subentry_data(snapshot.get("data"))
    except HomeAssistantError as err:
        log_flow_failure("snapshot_validation", err)
        raise BackupRestoreError(
            f"Config subentry snapshot is invalid: {err}", reason="invalid_snapshot"
        ) from err
    try:
        subentries = await _list_config_subentries(client, entry_id)
        current = _subentry_row(subentries, entry_id, subentry_id)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("subentry_preflight", err)
        detail = safe_failure_detail(err)
        raise BackupRestoreError(
            "Config subentry could not be checked"
            + (f" ({detail})" if detail else "")
            + "; restore was not attempted",
            reason=flow_failure_reason(err),
        ) from err
    if current is None:
        return await _recreate_config_subentry(
            client, entity_id, snapshot, data, subentries, replacement
        )
    if replacement is not None:
        raise BackupRestoreError(
            "Config subentry reappeared after its safety capture; not restored",
            reason="entry_still_exists",
        )

    async def reconfigure() -> dict[str, Any]:
        result = await restore_config_subentry(
            client,
            entry_id,
            subentry_id,
            snapshot["subentry_type"],
            data,
            current["data"],
            snapshot.get("title"),
        )
        await _put_title_back(client, entity_id, snapshot, data)
        return result

    expected, keys = _subentry_expectation(snapshot, data)
    return await apply_and_verify(
        "Config subentry",
        reconfigure,
        partial(
            verify_readback,
            partial(_fetch_config_subentry, client, entity_id),
            expected,
            keys,
        ),
    )


def _subentry_expectation(
    snapshot: dict[str, Any], data: dict[str, Any]
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """What a restored subentry must read back: its data, and its title when
    the snapshot recorded one (a flow may keep the name there, not in data)."""
    title = snapshot.get("title")
    if isinstance(title, str):
        return {"data": data, "title": title}, ("data", "title")
    return {"data": data}, ("data",)


async def _recreate_config_subentry(
    client: Any,
    entity_id: str,
    snapshot: dict[str, Any],
    data: dict[str, Any],
    siblings: list[dict[str, Any]],
    replacement: Replacement | None,
) -> dict[str, Any]:
    """Create a deleted subentry again from its snapshot; it gets a new id.

    While the subentry an earlier restore created for it is among ``siblings``,
    the entry's current subentries, no second copy is added. That one is known
    by its recorded id only: an entry can hold identical subentries, so one that
    looks like the snapshot can be a twin that was there all along.
    """
    entry_id, subentry_id = _subentry_target(entity_id)
    recreated = await replacement.read() if replacement is not None else None
    if recreated in [f"{entry_id}/{sub.get('subentry_id')}" for sub in siblings]:
        raise BackupRestoreError(
            f"An earlier restore already created config subentry {subentry_id} "
            f"again, as {recreated}; a second copy was not created. Remove "
            f"{recreated} first to restore this snapshot again",
            reason="already_recreated",
            entity_id=recreated,
        )
    try:
        result = await recreate_config_subentry(
            client, entry_id, snapshot["subentry_type"], data, snapshot.get("title")
        )
    except OptionsFlowError as err:
        log_flow_failure("subentry_recreation", err)
        raise BackupRestoreError(
            str(err)
            if err.reason or err.apply_status == "not_applied"
            else "Config subentry recreation did not complete normally; inspect "
            "the entry's subentries before retrying",
            apply_status=err.apply_status,
            reason=err.reason,
            fields=list(err.fields),
        ) from err
    target = f"{entry_id}/{result['subentry_id']}"
    if replacement is not None:
        await replacement.record(target)
    await _put_title_back(client, target, snapshot, data)
    expected, keys = _subentry_expectation(snapshot, data)
    verification = await verify_readback(
        partial(_fetch_config_subentry, client, target), expected, keys
    )
    if verification != "matched":
        raise BackupRestoreError(
            f"Config subentry was recreated as {target} but its data or title "
            "could not be verified",
            apply_status="applied",
            verification_status=verification,
            restore_mode="recreated",
            entry_id=entry_id,
            subentry_id=result["subentry_id"],
            entity_id=target,
        )
    return {**result, "original_subentry_id": subentry_id, "entity_id": target}


def _restored_outcome(result: Any, _entity_id: str) -> dict[str, Any]:
    """A restore ends verified; a recreated subentry is named by its new id."""
    outcome = {"apply_status": "applied", "verification_status": "matched"}
    if result.get("restore_mode") != "recreated":
        return outcome
    recreated = ("restore_mode", "entry_id", "subentry_id", "entity_id")
    return {**outcome, **{key: result[key] for key in recreated}}


HANDLER = DomainHandler(
    "helper_config_subentry",
    _fetch_config_subentry,
    _restore_config_subentry,
    # A second restore of the same subentry finds what the first one created.
    restore_guard=lambda manager, _client, data: manager.config_entry_write_guard(
        data["entity_id"]
    ),
    recreate=_restore_config_subentry,
    forces_safety_backup=True,
    restored_outcome=_restored_outcome,
)
