"""Find an entity registry entry by its id and write an entity backup back in process.

The server's entity backups (``ha_set_entity``, ``ha_remove_entity``) hold the
registry entry's settings and its ``id``. Core's ``config/entity_registry/*``
commands find an entry only by entity_id, merge ``categories`` scope by scope
and take only ``user`` for ``hidden_by`` and ``disabled_by``. The registry
itself finds the entry by its id, takes the whole ``categories`` dict and every
``RegistryEntryHider`` and ``RegistryEntryDisabler`` value, and keeps in
``deleted_entities`` the removed entries it can still give back. The server
leaves an enable to Core's update command (``backup_entities.py`` there).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import probatio
import voluptuous as vol
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _failure(code: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"success": False, "error": {"code": code, "message": message, **extra}}


def _live_entry(registry: Any, entry_id: str) -> Any:
    # ``async_get`` also takes an entity_id; only an entry with this id counts.
    entry = registry.async_get(entry_id)
    return entry if entry is not None and entry.id == entry_id else None


def _deleted(registry: Any, entry_id: str) -> dict[str, Any] | None:
    """What Core keeps of a removed entry: while its config entry exists, or
    for 30 days after it was orphaned (``kept_until``, the earliest Core purges
    it). None when Core keeps nothing."""
    for deleted in registry.deleted_entities.values():
        if deleted.id != entry_id:
            continue
        kept_until = None
        if deleted.orphaned_timestamp is not None:
            kept_until = datetime.fromtimestamp(
                deleted.orphaned_timestamp + er.ORPHANED_ENTITY_KEEP_SECONDS, UTC
            ).isoformat()
        return {
            "entity_id": deleted.entity_id,
            "config_entry_id": deleted.config_entry_id,
            "kept_until": kept_until,
        }
    return None


def _settings_schema(hass: HomeAssistant, entry: er.RegistryEntry) -> dict[str, Any]:
    """Core's editable registry fields, apart from identity and per-domain options."""
    _, schema = hass.data["websocket_api"]["config/entity_registry/update"]
    fields = {
        str(key): validator
        for key, validator in schema.schema.items()
        if str(key) in entry.extended_dict
    }
    # The transport id also names a registry field, the immutable entry id.
    fields.pop("id", None)
    fields.pop("entity_id")
    fields.pop("options")
    return fields


def _fields(
    hass: HomeAssistant, entry: er.RegistryEntry, settings: dict[str, Any]
) -> dict[str, Any]:
    """The saved fields in the types ``async_update_entity`` takes."""
    fields = _settings_schema(hass, entry)
    # The registry can restore enum values the user-facing command cannot set.
    registry_types = {
        "hidden_by": probatio.Any(None, probatio.Coerce(er.RegistryEntryHider)),
        "disabled_by": probatio.Any(None, probatio.Coerce(er.RegistryEntryDisabler)),
    }
    validate = probatio.Schema(
        {
            probatio.Optional(key): registry_types.get(key, validator)
            for key, validator in fields.items()
        }
    )
    update: dict[str, Any] = validate(settings)
    if "aliases" in update:
        update["aliases"] = er._deserialize_aliases(update["aliases"])
    if "labels" in update:
        update["labels"] = set(update["labels"])
    return update


def _write_options(
    hass: HomeAssistant, registry: Any, entry: Any, options: dict[str, Any]
) -> Any:
    for domain, saved in options.items():
        expose = (saved or {}).get("should_expose")
        if isinstance(expose, bool) and expose != (entry.options.get(domain) or {}).get(
            "should_expose"
        ):
            # Ahead of the options write: Core tells the assistant only when
            # this call is the one that changes the value.
            from homeassistant.components.homeassistant.exposed_entities import (
                async_expose_entity,
            )

            async_expose_entity(hass, domain, entry.entity_id, expose)
        entry = registry.async_update_entity_options(entry.entity_id, domain, saved)
    return entry


async def _entity_restore(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Write the saved settings onto the entry ``entry_id`` names.

    ``derive_disabled_by`` tells the server the saved disabler was omitted
    so Core's update command can derive it and report a reload or restart.
    One ``async_update_entity`` carries the rename and remaining settings, so a value
    Core refuses (a taken entity_id, an area on an entity without a name of its
    own) leaves the entry as it was. Options follow one domain at a time.
    """
    registry = er.async_get(hass)
    entry_id = msg["entry_id"]
    entry = _live_entry(registry, entry_id)
    if entry is None:
        return _failure(
            "entry_deleted",
            f"No entity registry entry has the id {entry_id}",
            deleted=_deleted(registry, entry_id),
        )
    if entry.entity_id != msg["entity_id"]:
        return _failure(
            "entity_identity_mismatch",
            f"The entry is {entry.entity_id} now, not {msg['entity_id']}",
        )
    try:
        update = _fields(hass, entry, msg["settings"])
        derive_disabled_by = (
            "disabled_by" in update and update["disabled_by"] in er._DERIVED_DISABLED_BY
        )
        if derive_disabled_by:
            del update["disabled_by"]
        if msg.get("new_entity_id"):
            update["new_entity_id"] = msg["new_entity_id"]
        entry = registry.async_update_entity(entry.entity_id, **update)
    except (ValueError, probatio.Invalid) as err:
        return _failure("invalid", str(err))
    entry = _write_options(hass, registry, entry, msg.get("options") or {})
    return {
        "success": True,
        "entity_entry": entry.extended_dict,
        "warnings": [],
        "derive_disabled_by": derive_disabled_by,
    }


async def _entity_entry(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Look up an immutable id for a restore, or snapshot a named entity."""
    registry = er.async_get(hass)
    if "entry_id" in msg:
        entry_id = msg["entry_id"]
        entry = _live_entry(registry, entry_id)
        if entry is not None:
            return {"entry": {"id": entry.id, "entity_id": entry.entity_id}}
        return {"entry": None, "deleted": _deleted(registry, entry_id)}
    if "entity_id" not in msg:
        raise vol.Invalid("Specify entry_id or entity_id")
    if (entry := registry.async_get(msg["entity_id"])) is None:
        return {"entry": None}
    row = entry.extended_dict
    settings = {key: row[key] for key in _settings_schema(hass, entry)}
    return {
        "entry": {
            "id": entry.id,
            "entity_id": entry.entity_id,
            **settings,
            "options": row["options"],
        }
    }


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="entity_entry",
        schema={
            vol.Exclusive("entry_id", "target"): str,
            vol.Exclusive("entity_id", "target"): cv.entity_id,
        },
        handler=_entity_entry,
        capability="entity_entry",
    ),
    ComponentCommand(
        name="entity_restore",
        schema={
            vol.Required("entry_id"): str,
            vol.Required("entity_id"): str,
            vol.Optional("new_entity_id"): str,
            vol.Required("settings"): dict,
            vol.Optional("options"): {str: vol.Any(dict, None)},
        },
        handler=_entity_restore,
        capability="entity_restore",
    ),
)
