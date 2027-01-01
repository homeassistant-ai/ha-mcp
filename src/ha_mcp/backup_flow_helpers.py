"""Flow helpers in the backup manager: the config-entry helpers a flow creates.

A flow helper (``helper_<type>`` for a type Core runs a config flow for, such
as ``derivative`` or ``min_max``) stores its settings in the config entry's
options instead of a storage collection. Its snapshot is read through the
component without starting a flow, and its restore puts the options back as they
were stored (``backup_stored_config``), or creates the entry again when it is gone.

``backup_helpers`` decides whether a helper is one of these and takes this
module's ``flow_helper_handler`` for its snapshots.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from typing import Any

from .backup_engine.base import BackupManagerBase
from .backup_engine.errors import (
    _CAPTURE_TRANSIENT_ERRORS,
    ApplyStatus,
    BackupCaptureSkipped,
    BackupReadError,
    BackupRestoreError,
    InvalidBackupSnapshotError,
    MandatoryBackupError,
    safe_failure_detail,
)
from .backup_engine.handlers import DomainHandler
from .backup_entity_ids import _restore_entity_ids, without_unrecorded_icon
from .backup_flow_restore import (
    apply_and_verify,
    flow_failure_reason,
    log_flow_failure,
    verify_readback,
)
from .backup_ha_io import (
    check_entity_collision,
    entity_registry_rows,
    require_dict,
    require_list,
    ws_send,
)
from .backup_stored_config import put_back, recreate_stored_entry, stored_version
from .client.rest_client import HomeAssistantError
from .redaction import placeholder_option_keys
from .tools.config_entry_flow import (
    CreationFlowError,
    ImpliedAnswers,
    recreate_flow_helper,
    restore_config_entry_options,
)
from .tools.helper_flows import listed_helper_flows

logger = logging.getLogger(__name__)


def flow_label(helper_type: str) -> str:
    return helper_type.replace("_", " ").capitalize()


def _flow_options(config: Any, helper_type: str) -> dict[str, Any]:
    """Require persisted flow-helper options that can safely be restored."""
    label = flow_label(helper_type)
    if not isinstance(config, dict):
        raise BackupReadError(
            f"{label} helper options must be an object", "invalid_options"
        )
    if not config:
        raise BackupCaptureSkipped(  # e.g. otp: all of it is in entry.data
            f"{label} helper has no stored options to back up or restore",
            "invalid_options",
        )
    # Neither a server sentinel nor the component's scrub is a usable
    # recovery value.
    if placeholder_option_keys(config):
        raise BackupReadError(
            f"{label} helper options contain redacted values; capture is incomplete",
            "redacted_options",
        )
    return config


async def _uncovered_error(client: Any, helper_type: str) -> BackupReadError:
    """Why the component's helper listing did not cover ``helper_type``.

    A helper flow Core lists is missing there when the component's own read of
    Core's loader failed (custom helper integrations drop out): a failed read.
    A type Core does not list is no helper at all, so there is nothing to back
    up. A failed read of Core's list raises instead.
    """
    if helper_type in await listed_helper_flows(client, helper_type):
        return BackupReadError(
            f"The component cannot authoritatively read {helper_type} helpers",
            f"{helper_type}_read_unsupported",
        )
    return BackupCaptureSkipped(
        f"{helper_type} is not a helper flow this Home Assistant lists",
        "unknown_helper_type",
    )


async def fetch_flow_helper(client: Any, entity_id: str, helper_type: str) -> Any:
    """Read a flow helper's options through the component, without starting a flow.

    Core's config-entry metadata and entity state omit this configuration.
    A missing/old component is an error, never a state-only snapshot. The
    component applies its normal secret scrub and never returns entry.data.
    """
    label = flow_label(helper_type)
    result = require_dict(
        await ws_send(
            client,
            {
                "type": "ha_mcp_tools/helpers_list",
                "helper_types": [helper_type],
            },
        ),
        "ha_mcp_tools/helpers_list",
    )
    if result.get("secret_scrub_degraded"):
        raise BackupReadError(
            f"{label} helper secret scrub is degraded; capture is unsafe",
            "secret_scrub_degraded",
        )
    covered = require_list(result.get("covered_types"), "helpers_list.covered_types")
    if helper_type not in covered:
        raise await _uncovered_error(client, helper_type)
    records = require_list(result.get("helpers"), "ha_mcp_tools/helpers_list.helpers")
    entries: dict[str, dict[str, Any]] = {}
    for raw_record in records:
        record = require_dict(raw_record, "helpers_list helper record")
        if record.get("kind") != "flow" or record.get("helper_type") != helper_type:
            continue
        entry_id = record.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id or entry_id in entries:
            raise BackupReadError(
                f"{label} helper listing has ambiguous identities",
                "ambiguous_entry_identity",
            )
        entries[entry_id] = record
    matches = [
        record
        for record in entries.values()
        if entity_id in (record["entry_id"], record.get("entity_id"))
    ]
    if len(matches) > 1:
        raise BackupReadError(f"{label} helper target is ambiguous", "ambiguous_target")
    if matches:
        record = matches[0]
        entry_id = record["entry_id"]
        if record.get("options_withheld"):
            raise BackupCaptureSkipped(
                f"{flow_label(helper_type)} helper belongs to a custom integration "
                "whose options the component withholds: none to back up or restore",
                "options_withheld",
            )
        registry = await entity_registry_rows(client)
        return {
            "entry_id": entry_id,
            "options": _flow_options(record.get("options"), helper_type),
            # The title and version Core stores the options under, and whether
            # they are all the entry holds (``options_only``).
            "stored": record["stored"],
            # Core's rows as it lists them; a restore reads their entity_id,
            # unique_id and name.
            "entities": [
                row for row in registry if row.get("config_entry_id") == entry_id
            ],
        }
    return None


def flow_entry_id(entity_id: str, config: Any, helper_type: str) -> str:
    """Resolve a captured alias to the stable identity used for diff and restore."""
    label = flow_label(helper_type)
    if not isinstance(entity_id, str) or not entity_id:
        raise HomeAssistantError(f"{label} helper snapshot has no target identity")
    snapshot = require_dict(config, f"{helper_type} helper snapshot")
    entry_id = snapshot.get("entry_id")
    if not isinstance(entry_id, str) or not entry_id:
        raise HomeAssistantError(
            f"{label} helper snapshot has no config-entry identity"
        )
    if entity_id != entry_id and "." not in entity_id:
        raise HomeAssistantError(
            f"{label} helper snapshot target does not match its entry"
        )
    return entry_id


def _validate_flow_snapshot(
    entity_id: str, config: Any, helper_type: str
) -> dict[str, Any]:
    """Reject corrupt stored data before accessing HA or making a change."""
    try:
        flow_entry_id(entity_id, config, helper_type)
        snapshot: dict[str, Any] = require_dict(
            config, f"{helper_type} helper snapshot"
        )
        _flow_options(snapshot.get("options"), helper_type)
    except HomeAssistantError as err:
        # These validators produce local messages without snapshot values.
        raise InvalidBackupSnapshotError(
            f"{flow_label(helper_type)} helper snapshot is invalid: {err}"
        ) from err
    return snapshot


def _flow_snapshot_for_restore(
    entity_id: str, config: Any, helper_type: str
) -> dict[str, Any]:
    try:
        return _validate_flow_snapshot(entity_id, config, helper_type)
    except InvalidBackupSnapshotError as err:
        log_flow_failure("snapshot_validation", err)
        raise BackupRestoreError(str(err), reason="invalid_snapshot") from err


async def restore_flow_helper(
    client: Any, entity_id: str, config: Any, helper_type: str
) -> Any:
    """Restore a flow helper's options, or recreate an authoritatively absent one.

    The options go back as Core stored them, or through the helper's options flow
    where that is not possible (``backup_stored_config``): a snapshot option none
    of its forms offers (fixed at creation, like a template's type) must then
    match the stored one, or the restore is refused unapplied.
    """
    label = flow_label(helper_type)
    snapshot = _flow_snapshot_for_restore(entity_id, config, helper_type)
    entry_id = flow_entry_id(entity_id, snapshot, helper_type)
    try:
        current = await fetch_flow_helper(client, entry_id, helper_type)
        if current is None:
            return await _recreate_flow_helper(client, entry_id, snapshot, helper_type)
    except BackupRestoreError as err:
        log_flow_failure("options_preflight", err)
        raise
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("options_preflight", err)
        raise BackupRestoreError(
            f"{label} helper could not be checked; restore was not attempted: {err}"
        ) from err
    options = _flow_options(snapshot.get("options"), helper_type)
    verify = partial(
        verify_readback,
        partial(fetch_flow_helper, client, entry_id, helper_type),
        {"entry_id": entry_id, "options": options},
        ("entry_id", "options"),
    )
    if (version := stored_version(snapshot)) is not None:
        fields = {"entry_id": entry_id, "options": options, **version}
        restored = await put_back(
            client, f"{label} helper", "stored_options_restore", fields, verify
        )
        if restored is not None:
            return restored
    implied: ImpliedAnswers = {}
    return await apply_and_verify(
        f"{label} helper",
        partial(
            restore_config_entry_options,
            client,
            entry_id,
            options,
            expected_domain=helper_type,
            fixed_options=current["options"],
            implied=implied,
        ),
        partial(verify, implied=implied),
    )


def _restored_outcome(result: Any, original_entry_id: str) -> dict[str, Any]:
    outcome = {"apply_status": "applied", "verification_status": "matched"}
    if result.get("restore_mode") != "recreated":
        return outcome
    return {
        **outcome,
        "restore_mode": "recreated",
        "original_entry_id": original_entry_id,
        "entity_id": result["entry_id"],
    }


def _flow_saved_entities(snapshot: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The entities a flow-helper snapshot recorded for its config entry.

    Each must derive its unique_id from the entry (see _recreated_unique_id),
    or the recreated entity it maps to cannot be found.
    """
    entities = snapshot.get("entities")
    if entities is None or entities == []:
        return None  # Older snapshots captured options without registry metadata.
    if not isinstance(entities, list):
        raise BackupRestoreError(
            "Helper snapshot has an invalid entity mapping", reason="invalid_snapshot"
        )
    seen: set[str] = set()
    for row in entities:
        entity_id = row.get("entity_id") if isinstance(row, dict) else None
        if (
            not isinstance(entity_id, str)
            or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", entity_id)
            or entity_id in seen
            or not isinstance(row.get("unique_id"), str)
            or snapshot["entry_id"] not in row["unique_id"]
            or not isinstance(row.get("name"), str | None)
        ):
            raise BackupRestoreError(
                "Helper snapshot has an unsupported entity mapping",
                reason="invalid_snapshot",
            )
        seen.add(entity_id)
    return entities


async def _flow_recreation_preflight(
    client: Any, entry_id: str, snapshot: dict[str, Any], helper_type: str
) -> list[dict[str, Any]] | None:
    """Confirm absence independently, then reject collisions before creating."""
    _flow_options(snapshot.get("options"), helper_type)
    saved = _flow_saved_entities(snapshot)
    # list_config_entries() drops malformed rows. Absence must be established
    # from the complete native response before a restore can create an entry.
    entries = require_list(
        await client.run_ws_command({"type": "config_entries/get"}), "config entries"
    )
    for raw_entry in entries:
        entry = require_dict(raw_entry, "config entry")
        if not isinstance(entry.get("entry_id"), str) or not entry["entry_id"]:
            raise BackupRestoreError("Config-entry listing is incomplete")
        if entry["entry_id"] == entry_id:
            raise BackupRestoreError(
                f"{flow_label(helper_type)} config entry still exists; recreation was not attempted",
                reason="entry_still_exists",
            )
    for row in saved or []:
        await check_entity_collision(client, row["entity_id"])
    return saved


def _recreates_as_stored(snapshot: dict[str, Any]) -> bool:
    """Not for an older snapshot, nor a helper that held more than options."""
    return stored_version(snapshot) is not None and snapshot["stored"]["options_only"]


async def _create_again(
    client: Any,
    snapshot: dict[str, Any],
    helper_type: str,
    implied: ImpliedAnswers | None,
) -> dict[str, Any]:
    """The helper's entry as it was stored, or through the ordinary helper flow
    (``implied``: :func:`_recreates_as_stored` says which)."""
    options = dict(snapshot["options"])
    if implied is None:
        return await recreate_stored_entry(
            client, helper_type, options, snapshot["stored"]
        )
    # A menu-rooted creation flow is answered from the snapshot's options (a
    # template's template_type names its branch).
    return await recreate_flow_helper(client, helper_type, options, implied=implied)


async def _recreate_flow_helper(
    client: Any, entry_id: str, snapshot: dict[str, Any], helper_type: str
) -> dict[str, Any]:
    """Create the deleted helper again; never retry uncertain writes."""
    label = flow_label(helper_type)
    snapshot = _flow_snapshot_for_restore(entry_id, snapshot, helper_type)
    implied: ImpliedAnswers | None = None if _recreates_as_stored(snapshot) else {}
    try:
        saved = await _flow_recreation_preflight(
            client, entry_id, snapshot, helper_type
        )
    except BackupRestoreError as err:
        log_flow_failure("recreation_preflight", err)
        raise
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("recreation_preflight", err)
        raise BackupRestoreError(
            f"{label} helper absence and entity IDs could not be verified; recreation was not attempted",
            reason="recreation_preflight_unavailable",
        ) from err
    try:
        result = await _create_again(client, snapshot, helper_type, implied)
    except CreationFlowError as err:
        log_flow_failure("create_entry", err)
        identity: dict[str, Any] = (
            {"entry_id": err.entry_id, "entity_id": err.entry_id}
            if err.entry_id
            else {}
        )
        raise BackupRestoreError(
            str(err),
            apply_status=err.apply_status,
            reason=err.reason
            or (
                "creation_outcome_unknown"
                if err.apply_status == "unknown"
                else "creation_flow_failed"
            ),
            fields=list(err.fields),
            restore_mode="recreated",
            original_entry_id=entry_id,
            **identity,
        ) from err
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("create_entry", err)
        raise BackupRestoreError(
            f"{label} helper creation outcome is unknown; inspect helpers before retrying",
            apply_status="unknown",
            reason="creation_outcome_unknown",
            restore_mode="recreated",
            original_entry_id=entry_id,
        ) from err
    new_entry_id = result.get("entry_id")
    if (
        not isinstance(new_entry_id, str)
        or not new_entry_id
        or new_entry_id == entry_id
    ):
        logger.warning(
            "Flow helper restore step=create_entry reason=missing_new_identity"
        )
        raise BackupRestoreError(
            f"{label} helper creation returned no new identity; inspect helpers before retrying",
            apply_status="unknown",
            reason="creation_outcome_unknown",
            original_entry_id=entry_id,
        )
    outcome = {
        "entry_id": new_entry_id,
        "entity_id": new_entry_id,
        "original_entry_id": entry_id,
        "restore_mode": "recreated",
    }
    # Options Core migrated read back in their new layout.
    keys = ("entry_id",) if result.get("migrated") else ("entry_id", "options")
    created = {"entry_id": new_entry_id, "options": snapshot["options"]}
    expected = {key: created[key] for key in keys}
    mapping: list[dict[str, str]] = []
    try:
        verification = await verify_readback(
            partial(fetch_flow_helper, client, new_entry_id, helper_type),
            expected,
            keys,
            implied=implied,
        )
        if verification != "matched":
            raise BackupRestoreError(
                f"{label} helper was recreated but its options could not be verified",
                verification_status=verification,
            )
        if saved is not None:
            mapping = await _restore_entity_ids(client, new_entry_id, entry_id, saved)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("recreation_readback", err)
        detail = (
            err.outcome
            if isinstance(err, BackupRestoreError)
            else {"verification_status": "unavailable"}
        )
        why = " ".join(["", *result.get("warnings", [])])
        raise BackupRestoreError(
            f"{label} helper was recreated but recovery is incomplete; inspect the new entry before retrying.{why}",
            **{**detail, **outcome, "apply_status": "applied"},
        ) from err
    response = {
        **result,
        **outcome,
        "entity_ids_restored": saved is not None,
        "entity_id_mapping": mapping,
    }
    if saved is None:
        response["warnings"] = [
            *result.get("warnings", []),
            "This snapshot has no entity mapping; the recreated helper may have a new entity ID.",
        ]
    return response


@asynccontextmanager
async def _restore_guard(
    manager: BackupManagerBase, _client: Any, data: dict[str, Any]
) -> AsyncIterator[None]:
    """Hold back every config-entry write until the restore has verified: a
    recreated entry is visible before the create's reply names it."""
    async with manager.config_entry_write_guard(data["entity_id"], exclusive=True):
        yield


def _restore_failure(
    step: str,
    err: BaseException,
    apply_status: ApplyStatus,
    label: str,
) -> BackupRestoreError | None:
    """Report a failed step without the submitted options a remote error may
    carry; an error that names its own outcome is kept."""
    if isinstance(err, BackupRestoreError):
        if step != "apply":  # the restore logs its own
            log_flow_failure(step, err)
        return None
    log_flow_failure(step, err)
    if isinstance(err, InvalidBackupSnapshotError):
        return BackupRestoreError(str(err), reason="invalid_snapshot")
    message = safe_failure_detail(err) or (
        f"{label} helper restore was not attempted; inspect the target and backup storage"
        if apply_status == "not_applied"
        else f"{label} helper restore outcome is unknown; inspect current options before retrying"
    )
    return BackupRestoreError(
        message, apply_status=apply_status, reason=flow_failure_reason(err)
    )


async def _compare(client: Any, data: dict[str, Any], current: Any) -> Any:
    """The options, which are what a restore of an existing entry applies;
    the registry metadata beside them is for a recreation only."""
    current = await without_unrecorded_icon(client, data, current)
    if current is None:
        return None
    data["config"] = {key: data["config"][key] for key in ("entry_id", "options")}
    return {key: current[key] for key in ("entry_id", "options")}


def flow_helper_handler(helper: DomainHandler, helper_type: str) -> DomainHandler:
    """``helper``, the handler any helper has, with the rules of a flow helper's
    snapshots."""
    label = flow_label(helper_type)

    def validate(data: dict[str, Any]) -> str:
        snapshot = _validate_flow_snapshot(
            data["entity_id"], data["config"], helper_type
        )
        entry_id: str = snapshot["entry_id"]
        return entry_id

    return replace(
        helper,
        restore=partial(restore_flow_helper, helper_type=helper_type),
        validate_snapshot=validate,
        restore_guard=_restore_guard,
        safety_target=None,
        live_target=None,
        probe_target=True,
        # A repeated restore needs no record: the entity ids the first one gave
        # back are taken.
        recreate=lambda client, entry_id, config, _replacement: _recreate_flow_helper(
            client, entry_id, config, helper_type
        ),
        forces_safety_backup=True,
        safety_missing=lambda: MandatoryBackupError(
            f"{label} helper no longer exists; restore was not attempted"
        ),
        restore_failure=partial(_restore_failure, label=label),
        restored_outcome=_restored_outcome,
        compare=_compare,
    )
