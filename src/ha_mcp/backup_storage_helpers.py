"""Storage helper backups: a helper kept in one of Core's storage collections.

The helper's type names its commands (``<type>/list``, ``<type>/update``). Its
entity's registry entry can carry the icon the user sees, so the snapshot
records that too. A tag and a zone, also kept in a collection, have rules of
their own in ``backup_tags`` and ``backup_zones``.
"""

from __future__ import annotations

from typing import Any

from .backup_entity_ids import update_with_registry_icon, with_registry_icon
from .backup_ha_io import entity_registry_rows
from .backup_helper_target import stored_items, stored_target, update_payload
from .backup_tags import restore_tag, tag_snapshot
from .backup_zones import restore_zone

_SNAPSHOT = {"tag": tag_snapshot}
_RESTORE = {"tag": restore_tag, "zone": restore_zone}


async def fetch_storage_helper(client: Any, entity_id: str, helper_type: str) -> Any:
    """Fetch a storage helper's full config from its ``<helper_type>/list``.

    A failed list or registry read propagates: maybe_snapshot logs a WARNING,
    or for a mandatory snapshot (a restore's safety backup) blocks the write,
    rather than silently skipping.
    """
    items = await stored_items(client, helper_type)
    by_id = {str(item.get("id")): item for item in items}
    storage_id, _ = stored_target(
        helper_type, entity_id, by_id, await entity_registry_rows(client)
    )
    item = by_id.get(storage_id) if storage_id else None
    if not item:
        return None
    if snapshot := _SNAPSHOT.get(helper_type):
        return await snapshot(client, item)
    return await with_registry_icon(client, helper_type, item)


async def restore_storage_helper(
    client: Any, entity_id: str, config: Any, helper_type: str
) -> Any:
    payload = update_payload(helper_type, entity_id, config)
    item_id = payload[f"{helper_type}_id"]
    if restore := _RESTORE.get(helper_type):
        return await restore(client, item_id, payload)
    return await update_with_registry_icon(client, helper_type, item_id, payload)
