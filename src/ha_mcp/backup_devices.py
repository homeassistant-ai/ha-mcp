"""Device backups: the registry fields ``ha_set_device`` changes.

A device deleted by ``ha_remove_device`` cannot be recreated through the
registry, so for that path the snapshot is an informational pre-delete record
and a restore is best-effort.
"""

from __future__ import annotations

from functools import partial
from typing import Any

from .backup_engine.handlers import DomainHandler
from .backup_ha_io import ws_send
from .backup_registry_items import compare_row
from .client.rest_client import HomeAssistantCommandError
from .tools.component_devices import fetch_device_via_component


async def _fetch_device(client: Any, device_id: str) -> Any:
    # Route the single-device capture through the component's ``device_get`` when
    # available (one in-process read of the raw DeviceEntry) instead of dumping the
    # whole registry. ``None``: no component, so scan the full list.

    result = await fetch_device_via_component(client, device_id)
    if result is not None:
        return result.get("device")
    items = await ws_send(client, {"type": "config/device_registry/list"})
    if not isinstance(items, list):
        return None
    for item in items:
        if item.get("id") == device_id:
            return item
    return None


async def _restore_device(client: Any, entity_id: str, config: Any) -> Any:
    # Re-apply the captured registry state. Uses the same field NAMES as
    # ``_update_device_internal`` but, unlike that partial-update path, always
    # sends all of them: restore reverts the device to the snapshot, so a
    # captured ``None`` area/name is intentionally re-applied (cleared).
    target = {"type": "config/device_registry/update", "device_id": entity_id}
    result: dict[str, Any] = await ws_send(
        client,
        {
            **target,
            "name_by_user": config.get("name_by_user"),
            "area_id": config.get("area_id"),
            "labels": config.get("labels", []),
        },
    )
    # On its own and only when changed: Core refuses a whole update for a
    # disabler only Home Assistant itself sets.
    saved, now = config.get("disabled_by"), result.get("disabled_by")
    if saved == now:
        return result
    try:
        return await ws_send(client, {**target, "disabled_by": saved})
    except HomeAssistantCommandError as err:
        if err.code != "invalid_format":
            raise
        refusal = f"disabled_by stays {now!r}: Home Assistant refused {saved!r}: {err}"
        return {**result, "warnings": [refusal]}


HANDLER = DomainHandler(
    "device", _fetch_device, _restore_device, compare=partial(compare_row, "device")
)
