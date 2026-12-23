"""Flow helpers in the backup manager: the config-entry helpers a flow creates.

A flow helper (``helper_<type>`` for a type Core runs a config flow for, such
as ``derivative`` or ``min_max``) stores its settings in the config entry's
options instead of a storage collection. Its snapshot is read through the
component without starting a flow, and its restore writes the options back
through the options flow, or creates the entry again when it is gone.

The engine pieces the flow code shares with
other domains (the entity registry rows, the apply-and-verify step, the entity
collision check) stay in ``backup_manager`` and are reached through
``_manager()``, as the other ``backup_<domain>`` modules do.
"""

from __future__ import annotations

import json
import logging
import re
from functools import partial
from typing import Any

from ._vendor.fastmcp.exceptions import ToolError
from .backup_entity_ids import _manager, _restore_entity_ids
from .client.rest_client import HomeAssistantError

logger = logging.getLogger(__name__)


class _FlowHelperReadError(HomeAssistantError):
    """A local validation failure with a safe diagnostic code."""

    def __init__(self, message: str, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class _FlowHelperBackupSkip(_FlowHelperReadError):
    """Nothing to back up: no stored or disclosed options, or no helper flow Core
    lists. Best-effort capture logs it at INFO."""


def _is_helper_domain(domain: str) -> bool:
    """A storage or flow helper, excluding the separate subentry handler."""
    return domain.startswith("helper_") and domain not in (
        "helper_",
        "helper_config_subentry",
    )


async def _is_flow_helper_domain(client: Any, domain: str) -> bool:
    from .tools.component_helper_collections import stored_collection_types

    # Not storage_helper_types: a helper_zone snapshot, from when
    # ha_config_set_helper wrote zones, holds a stored item.
    if not _is_helper_domain(domain):
        return False
    return _flow_type(domain) not in await stored_collection_types(client)


async def _is_flow_snapshot_domain(client: Any, domain: str) -> bool:
    """Whether a snapshot's helper type is one Core offers as a helper flow: a
    storage type whose collection is not loaded is still not one."""
    from .tools.helper_flows import helper_flow_types

    if not await _is_flow_helper_domain(client, domain):
        return False
    return _flow_type(domain) in await helper_flow_types(client)


def _flow_failure_reason(step: str, error: BaseException) -> str:
    if isinstance(error, _FlowHelperReadError):
        return error.reason
    if isinstance(error, _manager().BackupRestoreError):
        return str(error.outcome.get("reason") or "restore_refused")
    if isinstance(error, _manager().InvalidBackupSnapshotError):
        return "invalid_snapshot"
    if isinstance(error, _manager().MandatoryBackupError):
        return "backup_capture_failed"
    return "upstream_error"


def _log_flow_helper_failure(step: str, error: BaseException) -> None:
    # Remote exceptions can contain submitted options or credentials. Preserve
    # only local storage diagnostics and explicitly safe capture details.
    detail = _manager()._flow_safe_failure_detail(step, error)
    logger.warning(
        "Flow helper restore step=%s failed: %s reason=%s%s",
        step,
        type(error).__name__,
        _flow_failure_reason(step, error),
        f" detail={detail}" if detail else "",
    )


def _flow_type(domain: str) -> str:
    return domain.removeprefix("helper_")


def _flow_label(helper_type: str) -> str:
    return helper_type.replace("_", " ").capitalize()


def _flow_options(config: Any, helper_type: str) -> dict[str, Any]:
    """Require persisted flow-helper options that can safely be restored."""
    from .redaction import placeholder_option_keys

    label = _flow_label(helper_type)
    if not isinstance(config, dict):
        raise _FlowHelperReadError(
            f"{label} helper options must be an object", "invalid_options"
        )
    if not config:
        raise _FlowHelperBackupSkip(  # e.g. otp: all of it is in entry.data
            f"{label} helper has no stored options to back up or restore",
            "invalid_options",
        )
    # Neither a server sentinel nor the component's scrub is a usable
    # recovery value.
    if placeholder_option_keys(config):
        raise _FlowHelperReadError(
            f"{label} helper options contain redacted values; capture is incomplete",
            "redacted_options",
        )
    return config


async def _fetch_flow_helper(client: Any, entity_id: str, helper_type: str) -> Any:
    """Read a flow helper's options through the component, without starting a flow.

    Core's config-entry metadata and entity state omit this configuration.
    A missing/old component is an error, never a state-only snapshot. The
    component applies its normal secret scrub and never returns entry.data.
    """
    label = _flow_label(helper_type)
    result = _manager()._require_dict(
        await _manager()._ws_send(
            client,
            {
                "type": "ha_mcp_tools/helpers_list",
                "helper_types": [helper_type],
            },
        ),
        "ha_mcp_tools/helpers_list",
    )
    if result.get("secret_scrub_degraded"):
        raise _FlowHelperReadError(
            f"{label} helper secret scrub is degraded; capture is unsafe",
            "secret_scrub_degraded",
        )
    covered = _manager()._require_list(
        result.get("covered_types"), "helpers_list.covered_types"
    )
    if helper_type not in covered:
        from .tools.config_entry_backup import uncovered_flow_helper_error

        raise await uncovered_flow_helper_error(client, helper_type)
    records = _manager()._require_list(
        result.get("helpers"), "ha_mcp_tools/helpers_list.helpers"
    )
    entries: dict[str, dict[str, Any]] = {}
    for raw_record in records:
        record = _manager()._require_dict(raw_record, "helpers_list helper record")
        if record.get("kind") != "flow" or record.get("helper_type") != helper_type:
            continue
        entry_id = record.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id or entry_id in entries:
            raise _FlowHelperReadError(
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
        raise _FlowHelperReadError(
            f"{label} helper target is ambiguous", "ambiguous_target"
        )
    if matches:
        record = matches[0]
        entry_id = record["entry_id"]
        if record.get("options_withheld"):
            raise _FlowHelperBackupSkip(
                f"{_flow_label(helper_type)} helper belongs to a custom integration "
                "whose options the component withholds: none to back up or restore",
                "options_withheld",
            )
        registry = await _manager()._entity_registry_rows(client)
        return {
            "entry_id": entry_id,
            "options": _flow_options(record.get("options"), helper_type),
            # Core's rows as it lists them; a restore reads their entity_id,
            # unique_id and name.
            "entities": [
                row for row in registry if row.get("config_entry_id") == entry_id
            ],
        }
    return None


def _flow_entry_id(entity_id: str, config: Any, helper_type: str) -> str:
    """Resolve a captured alias to the stable identity used for diff and restore."""
    label = _flow_label(helper_type)
    if not isinstance(entity_id, str) or not entity_id:
        raise HomeAssistantError(f"{label} helper snapshot has no target identity")
    snapshot = _manager()._require_dict(config, f"{helper_type} helper snapshot")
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
        _flow_entry_id(entity_id, config, helper_type)
        snapshot: dict[str, Any] = _manager()._require_dict(
            config, f"{helper_type} helper snapshot"
        )
        _flow_options(snapshot.get("options"), helper_type)
    except HomeAssistantError as err:
        # These validators produce local messages without snapshot values.
        raise _manager().InvalidBackupSnapshotError(
            f"{_flow_label(helper_type)} helper snapshot is invalid: {err}"
        ) from err
    return snapshot


def _flow_snapshot_for_restore(
    entity_id: str, config: Any, helper_type: str
) -> dict[str, Any]:
    try:
        return _validate_flow_snapshot(entity_id, config, helper_type)
    except _manager().InvalidBackupSnapshotError as err:
        _log_flow_helper_failure("snapshot_validation", err)
        raise _manager().BackupRestoreError(
            str(err), reason="invalid_snapshot"
        ) from err


async def _restore_flow_helper(
    client: Any, entity_id: str, config: Any, helper_type: str
) -> Any:
    """Restore a flow helper's options, or recreate an authoritatively absent one.

    The snapshot goes through the helper's options flow. A snapshot option
    none of its forms offers (fixed at creation, like a template's type) must
    still match the stored one, or the restore is refused unapplied.
    """
    from .tools.config_entry_flow import restore_config_entry_options

    label = _flow_label(helper_type)
    snapshot = _flow_snapshot_for_restore(entity_id, config, helper_type)
    entry_id = _flow_entry_id(entity_id, snapshot, helper_type)
    try:
        current = await _fetch_flow_helper(client, entry_id, helper_type)
        if current is None:
            return await _recreate_flow_helper(client, entry_id, snapshot, helper_type)
    except _manager().BackupRestoreError as err:
        _log_flow_helper_failure("options_preflight", err)
        raise
    except _manager()._CAPTURE_TRANSIENT_ERRORS as err:
        _log_flow_helper_failure("options_preflight", err)
        raise _manager().BackupRestoreError(
            f"{label} helper could not be checked; restore was not attempted: {err}"
        ) from err
    options = _flow_options(snapshot.get("options"), helper_type)
    return await _manager()._apply_and_verify(
        f"{label} helper",
        partial(
            restore_config_entry_options,
            client,
            entry_id,
            options,
            expected_domain=helper_type,
            fixed_options=current["options"],
        ),
        partial(
            _manager()._verify_readback,
            partial(_fetch_flow_helper, client, entry_id, helper_type),
            {"entry_id": entry_id, "options": options},
            ("entry_id", "options"),
        ),
    )


def _flow_recreated_outcome(result: Any, original_entry_id: str) -> dict[str, Any]:
    if result.get("restore_mode") != "recreated":
        return {}
    return {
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
        raise _manager().BackupRestoreError(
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
            raise _manager().BackupRestoreError(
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
    entries = _manager()._require_list(
        await client._request("GET", "/config/config_entries/entry"), "config entries"
    )
    for raw_entry in entries:
        entry = _manager()._require_dict(raw_entry, "config entry")
        if not isinstance(entry.get("entry_id"), str) or not entry["entry_id"]:
            raise _manager().BackupRestoreError("Config-entry listing is incomplete")
        if entry["entry_id"] == entry_id:
            raise _manager().BackupRestoreError(
                f"{_flow_label(helper_type)} config entry still exists; recreation was not attempted",
                reason="entry_still_exists",
            )
    for row in saved or []:
        await _manager()._check_entity_collision(client, row["entity_id"])
    return saved


async def _recreate_flow_helper(
    client: Any, entry_id: str, snapshot: dict[str, Any], helper_type: str
) -> dict[str, Any]:
    """Create through the ordinary helper flow; never retry uncertain writes."""
    from .tools.config_entry_flow import CreationFlowError, recreate_flow_helper

    label = _flow_label(helper_type)
    snapshot = _flow_snapshot_for_restore(entry_id, snapshot, helper_type)
    try:
        saved = await _flow_recreation_preflight(
            client, entry_id, snapshot, helper_type
        )
    except _manager().BackupRestoreError as err:
        _log_flow_helper_failure("recreation_preflight", err)
        raise
    except _manager()._CAPTURE_TRANSIENT_ERRORS as err:
        _log_flow_helper_failure("recreation_preflight", err)
        raise _manager().BackupRestoreError(
            f"{label} helper absence and entity IDs could not be verified; recreation was not attempted",
            reason="recreation_preflight_unavailable",
        ) from err
    try:
        # A menu-rooted creation flow is answered from the snapshot's options
        # (a template's template_type names its branch).
        result = await recreate_flow_helper(
            client, helper_type, dict(snapshot["options"])
        )
    except CreationFlowError as err:
        _log_flow_helper_failure("create_entry", err)
        identity: dict[str, Any] = (
            {"entry_id": err.entry_id, "entity_id": err.entry_id}
            if err.entry_id
            else {}
        )
        raise _manager().BackupRestoreError(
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
    except _manager()._CAPTURE_TRANSIENT_ERRORS as err:
        _log_flow_helper_failure("create_entry", err)
        raise _manager().BackupRestoreError(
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
        raise _manager().BackupRestoreError(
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
    expected = {"entry_id": new_entry_id, "options": snapshot["options"]}
    mapping: list[dict[str, str]] = []
    try:
        verification = await _manager()._verify_readback(
            partial(_fetch_flow_helper, client, new_entry_id, helper_type),
            expected,
            ("entry_id", "options"),
        )
        if verification != "matched":
            raise _manager().BackupRestoreError(
                f"{label} helper was recreated but its options could not be verified",
                verification_status=verification,
            )
        if saved is not None:
            mapping = await _restore_entity_ids(client, new_entry_id, entry_id, saved)
    except _manager()._CAPTURE_TRANSIENT_ERRORS as err:
        _log_flow_helper_failure("recreation_readback", err)
        detail = (
            err.outcome
            if isinstance(err, _manager().BackupRestoreError)
            else {"verification_status": "unavailable"}
        )
        raise _manager().BackupRestoreError(
            f"{label} helper was recreated but recovery is incomplete; inspect the new entry before retrying",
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
            "This snapshot has no entity mapping; the recreated helper may have a new entity ID."
        ]
    return response


async def fetch_any_helper(client: Any, entity_id: str, helper_type: str) -> Any:
    """A helper's snapshot by its type's own fetch."""
    from .backup_helper_target import fetch_helper

    is_flow = await _is_flow_helper_domain(client, f"helper_{helper_type}")
    fetch = _fetch_flow_helper if is_flow else fetch_helper
    return await fetch(client, entity_id, helper_type)


async def restore_any_helper(
    client: Any, entity_id: str, config: Any, helper_type: str
) -> Any:
    """A helper's restore by its type, for a caller that has not read it."""
    try:
        is_flow = await _is_flow_helper_domain(client, f"helper_{helper_type}")
    except ToolError as err:  # nothing is sent before the type is known
        try:
            cause = (json.loads(str(err)).get("error") or {}).get("message")
        except ValueError:
            cause = None
        raise _manager().BackupRestoreError(
            f"{_flow_label(helper_type)} helper could not be checked; restore was "
            f"not attempted: {cause or err}"
        ) from err
    restore = _restore_flow_helper if is_flow else _manager()._restore_helper
    return await restore(client, entity_id, config, helper_type)
