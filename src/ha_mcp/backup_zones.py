"""The zone a zone tool names, its registry icon, and a removed zone on restore.

A zone's entity can carry an icon override in the entity registry (set with
ha_set_entity, or by older ha-mcp versions in place of the stored icon), so
the stored item alone can miss it: the snapshot records the registry's icon
too. Core's ``zone/update`` needs the
stored zone; once it was removed, the restore creates it again, and Core takes
the new zone's id from the slug of its name. Core keeps a removed zone's
registry entry for 30 days, so a zone created again under its old id in that
window gets back its entity_id (if still free), registry name, area, labels
and icon; otherwise, or under another id (the zone was renamed since it was
created, or its slug was taken), it gets a new entry. Either way the recorded
registry icon is written on top.

The home zone is not stored: its snapshot is the general settings that
``zone.home``'s state shows (its location and radius), under ``home_zone``,
restored with ``config/core/update`` as ``ha_set_zone`` writes them.
"""

from __future__ import annotations

from typing import Any

from .backup_engine.handlers import DomainHandler
from .backup_entity_ids import (
    restore_registry_icon,
    with_registry_icon,
    without_unrecorded_icon,
)
from .backup_ha_io import entity_registry_rows, require_list, ws_send
from .backup_helper_target import (
    stored_live_target,
    stored_safety_target,
    stored_target,
    update_payload,
)
from .backup_registry_items import _without
from .client.rest_client import HomeAssistantCommandError
from .tools.zone_home import (
    HOME_ZONE,
    is_home_zone_id,
    yaml_settings_warning,
)


async def fetch_zone(client: Any, zone_id: str) -> Any:
    """The snapshot of the zone ``ha_set_zone`` or ``ha_remove_zone`` changes,
    resolved by ``stored_target``: a bare id is a storage id, and only
    ``zone.<name>`` is the entity_id of a zone's registry entry, which also
    finds a renamed zone."""
    zones = require_list(await ws_send(client, {"type": "zone/list"}), "zone/list")
    stored = {str(zone.get("id")): zone for zone in zones}
    storage_id, _ = stored_target(
        "zone", zone_id, stored, await entity_registry_rows(client)
    )
    zone = stored.get(storage_id) if storage_id else None
    if zone is None and is_home_zone_id(zone_id):
        config = await client.get_config()
        state = await client.get_entity_state(HOME_ZONE)
        shown = state.get("attributes") or {}
        return {"home_zone": {key: config[key] for key in shown if key in config}}
    return await with_registry_icon(client, "zone", zone) if zone is not None else None


async def _recreate(client: Any, payload: dict[str, Any]) -> dict[str, Any]:
    """Create the removed zone again, unless an earlier restore already did.

    Core takes a created zone's id from the slug of its name. When that is the
    snapshot's id, a zone an earlier restore created has it, and a repeated
    restore is a plain ``zone/update`` that never gets here. When it is not
    (a zone renamed since it was created, or one created with a suffix), this
    restore's update fails too: a stored zone whose stored fields all equal the
    snapshot's is taken for the zone the earlier restore created and left as
    it is; Core allows identical zones, so ``restore_zone`` names it in a
    warning. Any other zone, even one with the same name, is not touched.
    """
    fields = {k: v for k, v in payload.items() if k not in ("type", "zone_id")}
    zones = require_list(await ws_send(client, {"type": "zone/list"}), "zone/list")
    restored = next((z for z in zones if _without(z, "id") == fields), None)
    if restored is not None:
        return {**restored, "restore_mode": "already_recreated"}
    created = await ws_send(client, {**fields, "type": "zone/create"})
    return {**created, "restore_mode": "recreated"}


async def restore_zone(client: Any, zone_id: str, payload: dict[str, Any]) -> Any:
    """``zone/update``, or a recreate when the zone was removed; then the
    registry icon the snapshot recorded. A snapshot without a ``registry_icon``
    key leaves the registry alone; a recorded ``None`` clears it. A repeated
    restore updates the zone again when the earlier one recreated it under the
    snapshot's id. Under another id (see ``_recreate``) that zone is left as it
    is, registry icon included, since it may be another, identical zone. A
    zone created since the removal can hold the freed id; the update then
    writes it, after the restore's safety backup of it.
    """
    if "home_zone" in payload:
        warned = await yaml_settings_warning(client)
        await ws_send(client, {"type": "config/core/update", **payload["home_zone"]})
        home: dict[str, Any] = payload["home_zone"]
        return {**home, "warnings": warned} if warned else home
    recorded = "registry_icon" in payload
    registry_icon = payload.pop("registry_icon", None)
    try:
        result = await ws_send(client, dict(payload))
    except HomeAssistantCommandError as err:
        if err.code != "not_found":
            raise
        result = await _recreate(client, payload)
        zone_id = result.get("id", zone_id)
    if result.get("restore_mode") == "already_recreated":
        warning = (
            f"Zone {zone_id} matches every stored field of the snapshot, so it was "
            "taken for the zone an earlier restore of this snapshot created and "
            "left unchanged, its registry icon included. Core allows identical "
            f"zones: if {zone_id} is a different zone, the removed zone was not "
            "created again."
        )
        if registry_icon is not None:
            warning += (
                f" The snapshot's registry icon is {registry_icon}; set it with "
                "ha_set_entity if the earlier restore could not."
            )
        return {**result, "warnings": [warning]}
    warnings: list[str] = []
    if result.get("icon") != payload.get("icon"):
        warnings.append(
            f"The zone keeps its stored icon {result.get('icon')}: Core's zone "
            "update cannot remove an icon stored after the snapshot."
        )
    if recorded:
        warnings += await restore_registry_icon(client, "zone", zone_id, registry_icon)
    return {**result, "warnings": warnings} if warnings else result


def _holds_home_zone(config: Any) -> bool:
    """Whether a snapshot holds the home zone of the general settings. It can
    be filed under ``home``, an id a stored zone named Home may take later, so
    its target is always ``zone.home``."""
    return isinstance(config, dict) and "home_zone" in config


async def _restore(client: Any, entity_id: str, config: Any) -> Any:
    payload = update_payload("zone", entity_id, config)
    return await restore_zone(client, payload["zone_id"], payload)


async def _safety_target(client: Any, entity_id: str, config: Any) -> str | None:
    if _holds_home_zone(config):
        return HOME_ZONE
    return await stored_safety_target("zone", client, entity_id, config)


async def _live_target(client: Any, entity_id: str, config: Any) -> str | None:
    if _holds_home_zone(config):
        return HOME_ZONE
    return await stored_live_target("zone", client, entity_id, config)


HANDLER = DomainHandler(
    "zone",
    fetch_zone,
    _restore,
    safety_target=_safety_target,
    live_target=_live_target,
    compare=without_unrecorded_icon,
)
