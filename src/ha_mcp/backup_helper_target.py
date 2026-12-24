"""The stored item a helper or zone tool writes, for its pre-write snapshot (#2632).

``ha_config_set_helper``, ``ha_remove_helpers_integrations`` and the zone tools
resolve their target as ``stored_target`` does: a bare id is a storage id,
and ``<type>.<name>`` is the entity_id of the item's registry entry, whose
``unique_id`` is the storage id. A renamed entity can carry another item's
id as its name, so a bare id never names an entity. The snapshot resolves
the same way, so it holds the item the write changes.
"""

from __future__ import annotations

from typing import Any

from .backup_ha_io import entity_registry_rows, require_list, ws_send
from .backup_manager import _CAPTURE_TRANSIENT_ERRORS, MandatoryBackupError
from .backup_registry_items import _without
from .tools.component_helper_collections import stored_collection_types


async def stored_items(client: Any, helper_type: str) -> list[Any]:
    listed = await ws_send(client, {"type": f"{helper_type}/list"})
    if helper_type == "person" and isinstance(listed, dict):
        listed = listed.get("storage")  # YAML-defined persons are not editable
    return require_list(listed, f"{helper_type}/list")


def stored_target(
    helper_type: str, target: str, stored_ids: Any, rows: list[Any]
) -> tuple[str | None, str | None]:
    """The storage id and entity_id of the stored helper ``target`` names.

    A bare ``target`` is a storage id; ``<type>.<name>`` is the entity_id of
    a registry entry on the type's platform, whose unique_id is the storage id.
    Its entity_id is None when the item has no registry entry, and both are
    None when nothing matches. A storage id from the registry need not be
    stored: a YAML helper has an entry but no stored item.
    """
    ids = {str(i) for i in stored_ids}
    own = [r for r in rows if r.get("platform") == helper_type]
    if target in ids:
        entity = next(
            (r.get("entity_id") for r in own if r.get("unique_id") == target), None
        )
        return target, entity
    row = next((r for r in own if r.get("entity_id") == target), None)
    if row is None or not row.get("unique_id"):
        return None, None
    return str(row["unique_id"]), target


async def stored_safety_target(
    platform: str, client: Any, entity_id: str, config: Any
) -> str | None:
    """The id a stored item's safety backup is taken under, None when the item
    the restore writes no longer exists.

    The restore writes the item by its storage id; the backup is keyed by the
    entity_id the item had, which a rename since can leave naming nothing, or
    another item. The registry entry whose unique_id is the stored id follows
    it. An item can outlive its registry entry, so only its absence from the
    stored items means it is gone: the restore recreates it or fails, and
    overwrites nothing that needs a backup.
    """
    stored = config.get("id") if isinstance(config, dict) else None
    if not stored or platform not in await stored_collection_types(client):
        return entity_id
    try:
        rows = await entity_registry_rows(client)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        raise MandatoryBackupError(
            f"the entity registry could not be read: {type(err).__name__}",
            safe_detail="the entity registry could not be read",
        ) from err
    target: str | None = next(
        (
            row["entity_id"]
            for row in rows
            if row.get("platform") == platform and row.get("unique_id") == str(stored)
        ),
        None,
    )
    if target is not None:
        return target
    try:
        items = await stored_items(client, platform)
    except _CAPTURE_TRANSIENT_ERRORS as err:
        raise MandatoryBackupError(
            f"the stored {platform} items could not be read: {type(err).__name__}",
            safe_detail=f"the stored {platform} items could not be read",
        ) from err
    if not any(str(item.get("id")) == str(stored) for item in items):
        return None
    # Without a registry entry the item is found by its storage id.
    return str(stored)


def update_payload(helper_type: str, entity_id: str, config: Any) -> dict[str, Any]:
    """The ``<helper_type>/update`` command that writes a snapshot's item back."""
    return {
        **_without(config, "id"),
        "type": f"{helper_type}/update",
        f"{helper_type}_id": config.get("id", entity_id),
    }
