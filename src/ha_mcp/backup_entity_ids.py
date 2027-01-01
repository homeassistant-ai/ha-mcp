"""Give a recreated flow helper's entities their saved IDs and names.

Also the registry icon a snapshot of a stored item (a helper, tag or zone)
carries beside the item itself.
"""

from __future__ import annotations

import asyncio
from contextlib import AbstractAsyncContextManager
from typing import Any

from ._vendor.websockets.exceptions import WebSocketException
from .backup_engine.errors import (
    _CAPTURE_TRANSIENT_ERRORS,
    BackupRestoreError,
)
from .backup_flow_restore import log_flow_failure
from .backup_ha_io import check_entity_collision, entity_registry_rows, ws_send
from .client.rest_client import HomeAssistantError
from .utils.registry_update_lock import registry_update_lock, registry_update_locks

# How long a restore waits for Core to register a recreated entry's entity.
RECREATED_ENTITY_WAIT_S = 5.0
_ICON_RESTORE_ERRORS: tuple[type[BaseException], ...] = (
    *_CAPTURE_TRANSIENT_ERRORS,
    WebSocketException,
)


async def created_entity(client: Any, entry_id: str, unique_id: str) -> dict[str, Any]:
    """Wait for the recreated entry's entity with ``unique_id``."""
    async with asyncio.timeout(RECREATED_ENTITY_WAIT_S):
        while True:
            rows: list[dict[str, Any]] = [
                row
                for row in await entity_registry_rows(client)
                if row.get("config_entry_id") == entry_id
                and row.get("unique_id") == unique_id
            ]
            if len(rows) > 1:
                raise HomeAssistantError("Recreated entity mapping is ambiguous")
            if rows:
                return rows[0]
            await asyncio.sleep(0.1)


def entity_id_locks(*entity_ids: str) -> AbstractAsyncContextManager[None]:
    """Hold the registry lock of each entity ID, in a stable order."""
    return registry_update_locks("entity", *entity_ids, lock=registry_update_lock)


async def registry_row(
    client: Any, platform: str, unique_id: str
) -> dict[str, Any] | None:
    """The entity-registry row of ``platform``'s entity with ``unique_id``."""
    rows = await entity_registry_rows(client)
    return next(
        (
            row
            for row in rows
            if row.get("platform") == platform and row.get("unique_id") == unique_id
        ),
        None,
    )


async def with_registry_icon(
    client: Any, platform: str, item: dict[str, Any]
) -> dict[str, Any]:
    """The stored item plus the icon its entity's registry entry sets, if any.

    The registry icon is the one the entity shows, and the helper tools write
    it there when Core's schema has no icon field or cannot be read (older
    versions also for zones and on every update), so the stored item alone
    can miss it. A failed registry read
    propagates, so the capture reports it instead of saving a snapshot
    without the icon.
    """
    entity = await registry_row(client, platform, str(item.get("id")))
    return {**item, "registry_icon": entity.get("icon") if entity else None}


async def restore_registry_icon(
    client: Any, platform: str, item_id: str, registry_icon: str | None
) -> list[str]:
    """Write the recorded registry icon back; problems come back as warnings,
    because the stored item was already restored."""
    try:
        entity = await registry_row(client, platform, item_id)
        if entity is None:
            if registry_icon is None:
                return []
            return [
                (
                    f"The registry icon {registry_icon} was not restored: "
                    f"{platform} {item_id} has no entity."
                )
            ]
        async with registry_update_lock("entity", entity["entity_id"]):
            await ws_send(
                client,
                {
                    "type": "config/entity_registry/update",
                    "entity_id": entity["entity_id"],
                    "icon": registry_icon,
                },
            )
    except _ICON_RESTORE_ERRORS as err:
        return [f"The {platform} was restored, but its registry icon was not: {err}"]
    return []


async def update_with_registry_icon(
    client: Any, platform: str, item_id: str, payload: dict[str, Any]
) -> Any:
    """``<platform>/update`` without the snapshot's registry icon, then the icon."""
    recorded = "registry_icon" in payload
    registry_icon = payload.pop("registry_icon", None)
    result = await ws_send(client, payload)
    warnings = (
        await restore_registry_icon(client, platform, item_id, registry_icon)
        if recorded
        else []
    )
    return {**result, "warnings": warnings} if warnings else result


async def without_unrecorded_icon(
    _client: Any, data: dict[str, Any], current: Any
) -> Any:
    """``current`` as a snapshot from before registry icons were recorded
    compares with it: its restore leaves the registry alone, so the icon is no
    difference."""
    if (
        isinstance(current, dict)
        and isinstance(data["config"], dict)
        and "registry_icon" not in data["config"]
    ):
        current.pop("registry_icon", None)
    return current


def _recreated_unique_id(saved: dict[str, Any], old_entry: str, new_entry: str) -> str:
    """Core derives a helper entity's unique_id from its config-entry ID."""
    return str(saved["unique_id"]).replace(old_entry, new_entry)


async def _restore_entity_ids(
    client: Any, entry_id: str, original_entry_id: str, saved_rows: list[dict[str, Any]]
) -> list[dict[str, str]]:
    """Give each recreated entity its saved ID/name, guarded by ownership.

    A failure part-way reports the entities already restored, so the outcome
    names every rename that did happen.
    """
    mapping: list[dict[str, str]] = []
    try:
        for saved in saved_rows:
            await _restore_entity_id(
                client, entry_id, original_entry_id, saved, mapping
            )
    except BackupRestoreError as err:
        err.outcome.setdefault("entity_id_mapping", mapping)
        raise
    except _CAPTURE_TRANSIENT_ERRORS as err:
        log_flow_failure("entity_rename", err)
        raise BackupRestoreError(
            "A recreated entity could not be found or restored",
            reason="upstream_error",
            entity_id_mapping=mapping,
            verification_status="unavailable",
        ) from err
    return mapping


async def _restore_entity_id(
    client: Any,
    entry_id: str,
    original_entry_id: str,
    saved: dict[str, Any],
    mapping: list[dict[str, str]],
) -> None:
    """Rename one recreated entity to its saved ID/name and record it."""
    unique_id = _recreated_unique_id(saved, original_entry_id, entry_id)
    row = await created_entity(client, entry_id, unique_id)
    source, target = row["entity_id"], saved["entity_id"]
    locked_ids = {source, target}
    async with entity_id_locks(*locked_ids):
        row = await created_entity(client, entry_id, unique_id)
        source = row["entity_id"]
        if source not in locked_ids:
            raise BackupRestoreError(
                "Recreated entity ID changed while waiting to restore it",
                reason="entity_identity_mismatch",
                verification_status="mismatched",
            )
        if source.split(".")[0] != target.split(".")[0]:
            raise BackupRestoreError(
                "Recreated entity has an unexpected domain",
                reason="entity_identity_mismatch",
                verification_status="mismatched",
            )
        await check_entity_collision(client, target, owned_entry_id=entry_id)
        update: dict[str, Any] = {
            "type": "config/entity_registry/update",
            "entity_id": source,
        }
        if source != target:
            update["new_entity_id"] = target
        if row.get("name") != saved.get("name"):
            update["name"] = saved.get("name")
        if len(update) > 2:
            try:
                await ws_send(client, update)
            except _CAPTURE_TRANSIENT_ERRORS as err:
                log_flow_failure("entity_rename", err)
                raise BackupRestoreError(
                    "The recreated helper's entity rename outcome is unknown",
                    reason="entity_rename_outcome_unknown",
                    entity_id_mapping=[
                        *mapping,
                        {"created_entity_id": source, "target_entity_id": target},
                    ],
                    verification_status="unavailable",
                ) from err
        actual = await created_entity(client, entry_id, unique_id)
        if actual["entity_id"] != target or actual.get("name") != saved.get("name"):
            raise BackupRestoreError(
                "Recreated entity identity did not match",
                reason="entity_identity_mismatch",
                verification_status="mismatched",
            )
        mapping.append({"created_entity_id": source, "restored_entity_id": target})
