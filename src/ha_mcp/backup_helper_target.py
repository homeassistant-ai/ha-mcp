"""The storage helper a helper tool writes, for its pre-write snapshot (#2632).

``ha_config_set_helper``, ``ha_remove_helpers_integrations`` and the zone tools
resolve their target as ``stored_target`` does: a bare id is a storage id,
and ``<type>.<name>`` is the entity_id of the helper's registry entry, whose
``unique_id`` is the storage id. A renamed entity can carry another helper's
id as its name, so a bare id never names an entity. The snapshot resolves
the same way, so it holds the item the write changes. A restore whose write
fails raises through ``raise_with_restore_outcome``, so its caller still learns
the safety backup to revert with.
"""

from __future__ import annotations

import json
from typing import Any, NoReturn

from ._vendor.fastmcp.exceptions import ToolError
from .backup_entities import current_entity_id
from .backup_entity_ids import _manager
from .backup_registry_items import REGISTRY_ITEM_DOMAINS
from .backup_scenes import current_scene_key, scene_key
from .backup_todo import current_key as todo_current_key
from .backup_todo import safety_target as todo_safety_target
from .tools.zone_home import HOME_ZONE


async def _stored_items(client: Any, helper_type: str) -> list[Any]:
    bm = _manager()
    listed = await bm._ws_send(client, {"type": f"{helper_type}/list"})
    if helper_type == "person" and isinstance(listed, dict):
        listed = listed.get("storage")  # YAML-defined persons are not editable
    items: list[Any] = bm._require_list(listed, f"{helper_type}/list")
    return items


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


async def fetch_helper(client: Any, entity_id: str, helper_type: str) -> Any:
    """Fetch a storage helper's full config from its ``<helper_type>/list``.

    Called for the storage helper types only; flow helpers (config
    entries) have their own handler family.
    A failed list or registry read propagates: maybe_snapshot logs a WARNING,
    or for a mandatory snapshot (a restore's safety backup) blocks the write,
    rather than silently skipping.
    """
    bm = _manager()
    items = await _stored_items(client, helper_type)
    by_id = {str(item.get("id")): item for item in items}
    storage_id, _ = stored_target(
        helper_type, entity_id, by_id, await bm._entity_registry_rows(client)
    )
    item = by_id.get(storage_id) if storage_id else None
    return await bm._registry_snapshot(client, helper_type, item) if item else None


async def safety_target(
    client: Any, domain: str, entity_id: str, config: Any
) -> str | None:
    """The id a restore's safety backup is taken under, None when the item
    the restore writes no longer exists.

    The restore writes a stored item by its id; the backup is keyed by the
    entity_id the item had, which a rename since can leave naming nothing, or
    another item. For a storage item the registry entry whose unique_id is the
    stored id follows it. An item can outlive its registry entry, so only its
    absence from the stored items means it is gone: the restore recreates it or
    fails, and overwrites nothing that needs a backup. A todo item is followed
    by its uid (``backup_todo.safety_target``), a scene by the storage key its
    snapshot holds, gone once no scene is stored under it.
    """
    if domain == "todo_item":
        return await todo_safety_target(client, entity_id, config)
    bm = _manager()
    if domain == "entity":
        return await current_entity_id(client, entity_id, config)
    if domain == "scene":
        try:
            return await current_scene_key(client, entity_id, config)
        except bm._CAPTURE_TRANSIENT_ERRORS as err:
            raise bm.MandatoryBackupError(
                f"the stored scenes could not be read: {type(err).__name__}",
                safe_detail="the stored scenes could not be read",
            ) from err
    platform = domain.removeprefix("helper_")
    stored = config.get("id") if isinstance(config, dict) else None
    from .tools.component_helper_collections import storage_helper_types

    if (
        not stored
        or not (domain.startswith("helper_") or domain == "zone")
        or platform not in await storage_helper_types(client)
    ):
        return HOME_ZONE if _holds_home_zone(domain, config) else entity_id
    try:
        rows = await bm._entity_registry_rows(client)
    except bm._CAPTURE_TRANSIENT_ERRORS as err:
        raise bm.MandatoryBackupError(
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
        items = await _stored_items(client, platform)
    except bm._CAPTURE_TRANSIENT_ERRORS as err:
        raise bm.MandatoryBackupError(
            f"the stored {platform} items could not be read: {type(err).__name__}",
            safe_detail=f"the stored {platform} items could not be read",
        ) from err
    if not any(str(item.get("id")) == str(stored) for item in items):
        return None
    # Without a registry entry the item is found by its storage id.
    return str(stored)


def require_holds(config: Any, stored: Any, entity_id: str) -> None:
    """Block a restore whose safety backup would hold another item than the
    one it overwrites: an entity_id the registry cannot follow, renamed since
    the backup, can name another item."""
    held = config.get("id") if isinstance(config, dict) else None
    if held != stored:
        raise _manager().BackupRestoreError(
            f"Restore blocked: the safety backup would hold {held}, not {stored}, "
            f"which this restore overwrites: {entity_id} names another item since "
            "this backup. Nothing was changed.",
            reason="backup_capture_failed",
            suggestions=[
                f"Find the current entity_id of {stored} with ha_search",
                f"If {stored} has no entity, rename the entity that holds {entity_id}",
            ],
        )


def raise_with_restore_outcome(err: BaseException, outcome: dict[str, Any]) -> NoReturn:
    """Raise a failed restore write's error with the restore's outcome.

    Every error keeps the outcome as ``restore_outcome`` for the Settings
    handler and is raised again as it is. A tool error reaches the MCP client
    as its JSON text alone, so it is raised as a copy with the outcome in that
    text as ``data``, chained to the original so logs keep where it failed.
    """
    err.restore_outcome = outcome  # type: ignore[attr-defined]
    original: BaseException = err
    if not isinstance(err, ToolError):
        raise original
    try:
        reply = json.loads(str(err))
    except ValueError:
        reply = None  # raised below, outside this handler, to keep its context
    if not isinstance(reply, dict):
        raise original
    data = reply.get("data")
    reply["data"] = {**data, **outcome} if isinstance(data, dict) else outcome
    carried = ToolError(
        json.dumps(reply, indent=2, default=str), log_level=err.log_level
    )
    carried.__dict__.update(err.__dict__)
    raise carried from err


def note_no_safety_backup(
    outcome: Any, domain: str, target: str | None, config: Any
) -> None:
    """Say why a restore goes ahead without a safety backup."""
    if target is None:  # safety_target: the stored item no longer exists
        # An entity snapshot's "id" is its registry entry id, not a name to show;
        # a todo snapshot has none.
        key = {"entity": "entity_id", "todo_item": "summary"}.get(domain, "id")
        stored = config.get(key) if isinstance(config, dict) else None
        outcome["warnings"] = [
            (
                f"No safety backup was taken: {domain.removeprefix('helper_')} "
                f"{stored} no longer exists, "
                "so this restore overwrites none of its state."
            )
        ]
        return
    if domain in REGISTRY_ITEM_DOMAINS:
        # These ids never change on a rename, so a missing id means the item was
        # deleted; the restore creates it again, or finds the one an earlier
        # restore created.
        outcome["warnings"] = [
            (
                f"No safety backup was taken: {target} no longer exists, so this "
                "restore overwrites none of its state."
            )
        ]
        return
    outcome["warnings"] = [
        (
            f"No safety backup was taken: nothing was found under {target}. If it "
            "was renamed since this backup, the restore overwrites its current state "
            "without one."
        )
    ]


def _holds_home_zone(domain: str, config: Any) -> bool:
    """Whether a snapshot holds the home zone of the general settings. It can
    be filed under ``home``, an id a stored zone named Home may take later, so
    its target is always ``zone.home``."""
    return domain == "zone" and isinstance(config, dict) and "home_zone" in config


async def comparison_target(
    client: Any, domain: str, data: dict[str, Any]
) -> str | None:
    """The id the item a snapshot holds has now."""
    target: str = data["entity_id"]
    config = data["config"]
    if domain == "entity":
        return await current_entity_id(client, target, config)
    if domain == "todo_item":
        return todo_current_key(target, config)
    if domain == "scene":
        return scene_key(config) or target
    if _holds_home_zone(domain, config):
        return HOME_ZONE
    return target
