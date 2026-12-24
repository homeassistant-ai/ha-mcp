"""Dashboard resource backups, over Core's ``lovelace/resources`` commands.

Rows store the resource type as ``type``; the create/update field is
``res_type``. A restore of a deleted resource re-creates it under a new id, so
a snapshot falls back to the row that holds its url and type; Core does not
keep urls unique, so a row that only shares the url is another resource and is
left alone.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import Any

from .backup_ha_io import require_list, ws_send
from .backup_manager import BackupRestoreError, DomainHandler
from .backup_registry_items import _without
from .client.rest_client import HomeAssistantCommandError
from .tools.resource_patch import resource_write_lock
from .utils.registry_update_lock import registry_update_lock


async def _dashboard_resources(client: Any) -> list[Any]:
    return require_list(
        await ws_send(client, {"type": "lovelace/resources"}), "lovelace/resources"
    )


async def _fetch_dashboard_resource(client: Any, entity_id: str) -> Any:
    resources = await _dashboard_resources(client)
    return next((r for r in resources if str(r.get("id")) == entity_id), None)


async def _dashboard_resource_like(client: Any, config: dict[str, Any]) -> Any:
    """The live row with the snapshot's url and type, else ``None``."""
    resources = await _dashboard_resources(client)
    return next(
        (
            r
            for r in resources
            if r.get("url") == config["url"] and r.get("type") == config.get("type")
        ),
        None,
    )


async def _restore_dashboard_resource(client: Any, entity_id: str, config: Any) -> Any:
    payload = _without(config, "id", "type")
    if "type" in config:  # Core imported old ``resources:`` entries without one
        payload["res_type"] = config["type"]
    update = {"type": "lovelace/resources/update", "resource_id": entity_id}
    async with registry_update_lock("dashboard_resource", entity_id):  # the tool's lock
        try:
            return await ws_send(client, {**update, **payload})
        except HomeAssistantCommandError as err:
            if err.code != "not_found":  # not_found: deleted since the snapshot
                raise
    live = await _dashboard_resource_like(client, config)
    if live is not None:  # an earlier restore re-created it
        return live
    if "type" not in config:  # create requires one; never guess it
        raise BackupRestoreError(
            f"Dashboard resource {config['url']!r} was stored without a type, and "
            "Home Assistant needs one to create it; create it again with a type",
            reason="invalid_snapshot",
        )
    return await ws_send(client, {"type": "lovelace/resources/create", **payload})


async def _compare(client: Any, data: dict[str, Any], current: Any) -> Any:
    if current is not None:
        return current
    # A re-created resource carries a Core-generated id, which is not a
    # difference the snapshot can restore.
    live = await _dashboard_resource_like(client, data["config"])
    return None if live is None else {**live, "id": data["config"].get("id")}


def _write_guard(
    _manager: Any, _client: Any, entity_id: str
) -> AbstractAsyncContextManager[Any]:
    """The per-resource lock, so the snapshot, the tool's own read (an
    ``edits=`` patch) and its write cannot interleave with another write
    through this server. Writes from the Home Assistant UI or other processes
    are not serialized, so the snapshot can predate an edit made there that the
    write then replaces. The resource tools must not take the lock again:
    ``asyncio.Lock`` is not reentrant.
    """
    return resource_write_lock(entity_id)


HANDLER = DomainHandler(
    "dashboard_resource",
    _fetch_dashboard_resource,
    _restore_dashboard_resource,
    compare=_compare,
    write_guard=_write_guard,
)
