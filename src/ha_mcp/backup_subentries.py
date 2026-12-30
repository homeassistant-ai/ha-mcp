"""Config subentry backups: the data of an integration's subentries.

A config subentry (a conversation agent or an AI task of an integration, for
example) is keyed ``<entry_id>/<subentry_id>``. Its snapshot is read through the
``ha_mcp_tools`` component, since Core lists subentries without their data, and
its restore puts them back as stored, a deleted one under its own id, or through
the subentry's flows where that is not possible (``backup_stored_config``).
"""

from __future__ import annotations

from functools import partial
from typing import Any, NamedTuple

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
from .backup_stored_config import Verdict, put_back, stored_version, without_stored
from .client.rest_client import HomeAssistantError
from .redaction import placeholder_option_keys
from .tools.component_api import component_supports, get_component_caps
from .tools.config_subentry_restore import (
    SubentryRecreationError,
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
                "include_version": True,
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
        {**sub, "stored": _stored(entry, sub)}
        for entry in entries
        for sub in require_list(
            require_dict(entry, "config entry").get("subentries") or [],
            "config_entries.subentries",
        )
        if isinstance(sub, dict)
    ]


def _stored(entry: dict[str, Any], sub: dict[str, Any]) -> dict[str, Any]:
    """What Core stores beside the data: the parent entry's version, which the
    data's layout follows, and the subentry's unique id."""
    return {
        "version": entry["version"],
        "minor_version": entry["minor_version"],
        "unique_id": sub.get("unique_id"),
    }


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
        "stored": match["stored"],
    }


async def _put_stored(client: Any, found: _Checked) -> dict[str, Any] | None:
    """The subentry as Core stored it, under its own id; ``None`` when the
    snapshot records no version or the parent entry has another one now."""
    snapshot = found.snapshot
    if (version := stored_version(snapshot)) is None:
        return None
    expected = {key: snapshot[key] for key in ("title", "data", "stored")}
    verify = partial(
        verify_readback,
        partial(
            _fetch_config_subentry, client, f"{found.entry_id}/{found.subentry_id}"
        ),
        expected,
        tuple(expected),
    )
    fields = {
        "entry_id": found.entry_id,
        "subentry_id": found.subentry_id,
        "subentry_type": snapshot["subentry_type"],
        "title": snapshot["title"],
        "unique_id": snapshot["stored"]["unique_id"],
        "data": found.data,
        **version,
    }
    return await put_back(
        client, "Config subentry", "stored_subentry_restore", fields, verify
    )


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


class _Checked(NamedTuple):
    """A snapshot that fits its target, and what the entry holds now."""

    entry_id: str
    subentry_id: str
    snapshot: dict[str, Any]
    data: dict[str, Any]
    siblings: list[dict[str, Any]]
    current: dict[str, Any] | None


async def _preflight(client: Any, entity_id: str, config: Any) -> _Checked:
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
        siblings = await _list_config_subentries(client, entry_id)
        current = _subentry_row(siblings, entry_id, subentry_id)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("subentry_preflight", err)
        detail = safe_failure_detail(err)
        raise BackupRestoreError(
            "Config subentry could not be checked"
            + (f" ({detail})" if detail else "")
            + "; restore was not attempted",
            reason=flow_failure_reason(err),
        ) from err
    return _Checked(entry_id, subentry_id, snapshot, data, siblings, current)


async def _saved_by_flow(
    client: Any, entity_id: str, before: dict[str, Any], data: dict[str, Any]
) -> Verdict:
    """Whether the reconfigure flow saved: Core ends it with an abort either way,
    and one that refused leaves the subentry as it was."""
    try:
        row = await _fetch_config_subentry(client, entity_id)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("readback", err)
        return "unavailable"
    refused = json_equal(row, before) and not json_equal(before["data"], data)
    return "mismatched" if refused else "matched"


async def _restore_config_subentry(client: Any, entity_id: str, config: Any) -> Any:
    """Restore a subentry as Core stored it, or through its reconfigure flow
    where that is not possible (``backup_stored_config``).

    In the flow, a snapshot field none of the reconfigure forms offers must still
    match the stored one. When Home Assistant marks the last form (``last_step``)
    that is checked before anything is submitted; otherwise the forms are applied
    and the readback reports the mismatch.
    """
    found = await _preflight(client, entity_id, config)
    if (current := found.current) is None:
        raise BackupRestoreError(
            "Config subentry was removed after its safety backup was taken; nothing "
            "was changed. Restore this snapshot again to create it",
            reason="entry_deleted",
        )
    snapshot, data = found.snapshot, found.data

    async def reconfigure() -> dict[str, Any]:
        result = await restore_config_subentry(
            client,
            found.entry_id,
            found.subentry_id,
            snapshot["subentry_type"],
            data,
            current["data"],
            snapshot.get("title"),
        )
        await _put_title_back(client, entity_id, snapshot, data)
        return result

    if (
        stored_version(snapshot) == stored_version(current)
        and snapshot["stored"]["unique_id"] != current["stored"]["unique_id"]
    ):
        # Only the integration's own flow moves what hangs on the unique id with
        # it (Tomorrow.io: its entities), so nothing is put back when it refuses.
        # What it leaves out goes back below.
        saved = partial(_saved_by_flow, client, entity_id, current, data)
        await apply_and_verify("Config subentry", reconfigure, saved)
    if (restored := await _put_stored(client, found)) is not None:
        return restored
    expected, keys = _subentry_expectation(snapshot, data)
    verify = partial(
        verify_readback,
        partial(_fetch_config_subentry, client, entity_id),
        expected,
        keys,
    )
    return await apply_and_verify("Config subentry", reconfigure, verify)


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
    client: Any, entity_id: str, config: Any, replacement: Replacement
) -> dict[str, Any]:
    """Create a deleted subentry again from its snapshot: under its own id, or
    where that is not possible (``backup_stored_config``) through its create flow,
    which gives it a new one.

    While the subentry an earlier restore created for it is still there, no
    second copy is added. That one is known by its recorded id only: an entry
    can hold identical subentries, so one that looks like the snapshot can be a
    twin that was there all along.
    """
    found = await _preflight(client, entity_id, config)
    entry_id, snapshot, data = found.entry_id, found.snapshot, found.data
    if found.current is not None:
        raise BackupRestoreError(
            "Config subentry reappeared after its safety capture; not restored",
            reason="entry_still_exists",
        )
    earlier = await replacement.read()
    if earlier in [f"{entry_id}/{row.get('subentry_id')}" for row in found.siblings]:
        raise BackupRestoreError(
            f"An earlier restore already created config subentry {found.subentry_id} "
            f"again, as {earlier}; a second copy was not created. Remove "
            f"{earlier} first to restore this snapshot again",
            reason="already_recreated",
            entity_id=earlier,
        )
    if (restored := await _put_stored(client, found)) is not None:
        return {
            **restored,
            "restore_mode": "recreated",
            "subentry_id": found.subentry_id,
            "entity_id": entity_id,
        }

    async def recreated_as(subentry_id: str) -> dict[str, Any]:
        """Record the new subentry; what the restore reports about it."""
        target = f"{entry_id}/{subentry_id}"
        named: dict[str, Any] = {
            "restore_mode": "recreated",
            "entry_id": entry_id,
            "subentry_id": subentry_id,
            "entity_id": target,
        }
        warnings = [
            (
                f"{entry_id}/{row['subentry_id']} already held this backup's data "
                "and title. If an earlier restore created it, remove one of the two."
            )
            for row in found.siblings
            if row.get("subentry_type") == snapshot["subentry_type"]
            and json_equal(row.get("data"), data)
            and row.get("title") == snapshot.get("title")
        ]
        if not await replacement.record(target):
            warnings.append(
                f"{target} was created, but the backup folder could not record it: "
                "restoring this backup again adds a second copy."
            )
        return {**named, "warnings": warnings} if warnings else named

    try:
        result = await recreate_config_subentry(
            client, entry_id, snapshot["subentry_type"], data, snapshot.get("title")
        )
    except SubentryRecreationError as err:
        log_flow_failure("subentry_recreation", err)
        raise BackupRestoreError(
            str(err)
            if err.reason or err.apply_status == "not_applied"
            else "Config subentry recreation did not complete normally; inspect "
            "the entry's subentries before retrying",
            apply_status=err.apply_status,
            reason=err.reason,
            fields=list(err.fields),
            **(await recreated_as(err.subentry_id) if err.subentry_id else {}),
        ) from err
    named = await recreated_as(result["subentry_id"])
    target = named["entity_id"]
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
            **named,
        )
    return {**result, **named, "original_subentry_id": found.subentry_id}


def _restored_outcome(result: Any, _entity_id: str) -> dict[str, Any]:
    """A restore ends verified; a recreated subentry is named by the id it has now."""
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
    recreate=_recreate_config_subentry,
    compare=without_stored,
    forces_safety_backup=True,
    restored_outcome=_restored_outcome,
)
