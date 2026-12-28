"""Put stored config-entry options and subentry data back, for the server's backups.

A backup holds what Core stored: the options or data, and the config-entry
version they were stored under. What a form takes is the integration's own
business and need not look the same (a time-of-day helper stores
``after: {time: ...}`` for its form's ``after_time``), so a snapshot goes back
through ``hass.config_entries``, not through a form. Core migrates options of an
older version when it sets the entry up, as it does at startup.

A migration can read ``entry.data``, which no backup holds. An older version is
therefore only put back on an entry that keeps nothing but options, as Core's
helper flows do; for any other entry the reply is ``version_changed`` and
nothing is written. HA-MCP's own entries are never written (``own_entry``): they
run the server that asks.
"""

from __future__ import annotations

import contextlib
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand
from .const import DOMAIN
from .flow_step import entry_after

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def stored_version(entry: ConfigEntry) -> dict[str, int]:
    """The version Core stored the entry's options and data under."""
    return {"version": entry.version, "minor_version": entry.minor_version}


def options_only(entry: ConfigEntry) -> bool:
    """Whether the options are all the entry holds, so that they recreate it."""
    return not (entry.data or entry.subentries or entry.unique_id)


def _same_version(entry: ConfigEntry, msg: dict[str, Any]) -> bool:
    return _version_of(entry) == (msg["version"], msg["minor_version"])


def _version_of(entry: ConfigEntry) -> tuple[int, int]:
    return entry.version, entry.minor_version


def _refused(why: str) -> dict[str, Any]:
    return {"applied": False, "refused": why}


async def _applied(
    hass: HomeAssistant, entry: ConfigEntry, modified_before: Any, *, reload: bool
) -> dict[str, Any]:
    """Reload the entry as Core does after a flow changed it (an update listener
    does it itself) and describe it."""
    from homeassistant.config_entries import OperationNotAllowed

    if reload or not entry.update_listeners:
        # An entry Core cannot reload keeps the change for its next setup; the
        # reply carries its state.
        with contextlib.suppress(OperationNotAllowed):
            await hass.config_entries.async_reload(entry.entry_id)
    return {"applied": True, **await entry_after(entry, modified_before)}


async def _restore_options(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The snapshot's options and version on an existing entry. Options Core
    cannot migrate are taken back off (``migration_failed``)."""
    from homeassistant.config_entries import ConfigEntryState

    entry = hass.config_entries.async_get_known_entry(msg["entry_id"])
    if entry.domain == DOMAIN:
        return _refused("own_entry")
    same_version = _same_version(entry, msg)
    older = (msg["version"], msg["minor_version"]) < _version_of(entry)
    if not (same_version or (older and options_only(entry))):
        return _refused("version_changed")
    options, version = dict(entry.options), stored_version(entry)
    modified = entry.modified_at
    hass.config_entries.async_update_entry(
        entry,
        options=msg["options"],
        version=msg["version"],
        minor_version=msg["minor_version"],
    )
    reply = await _applied(hass, entry, modified, reload=not same_version)
    if entry.state is ConfigEntryState.MIGRATION_ERROR:
        # Core sets an entry in this state up again only when it starts.
        hass.config_entries.async_update_entry(
            entry,
            options=options,
            version=version["version"],
            minor_version=version["minor_version"],
        )
        return _refused("migration_failed")
    return {
        **reply,
        # A disabled entry keeps the older version until it is enabled.
        "migrated": not _same_version(entry, msg),
        "loaded": entry.state is ConfigEntryState.LOADED,
    }


async def _recreate_entry(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """A deleted options-only entry, added as Core adds one a flow created."""
    from homeassistant.config_entries import (
        SOURCE_USER,
        ConfigEntry,
        ConfigEntryState,
    )

    if msg["domain"] == DOMAIN:
        return _refused("own_entry")
    entry: ConfigEntry = ConfigEntry(
        data={},
        discovery_keys=MappingProxyType({}),
        domain=msg["domain"],
        minor_version=msg["minor_version"],
        options=msg["options"],
        source=SOURCE_USER,
        subentries_data=None,
        title=msg["title"],
        unique_id=None,
        version=msg["version"],
    )
    await hass.config_entries.async_add(entry)
    if entry.state is ConfigEntryState.MIGRATION_ERROR:
        await hass.config_entries.async_remove(entry.entry_id)
        return _refused("migration_failed")
    reply = await entry_after(entry, None)
    migrated = not _same_version(entry, msg)
    return {"applied": True, **reply, "migrated": migrated}


async def _restore_subentry(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The snapshot's data and title on a subentry, or the deleted subentry
    under its own id again."""
    from homeassistant.config_entries import ConfigSubentry

    entry = hass.config_entries.async_get_known_entry(msg["entry_id"])
    if entry.domain == DOMAIN:
        return _refused("own_entry")
    if not _same_version(entry, msg):
        return _refused("version_changed")
    modified = entry.modified_at
    current = entry.subentries.get(msg["subentry_id"])
    if current is None:
        subentry = ConfigSubentry(
            data=MappingProxyType(msg["data"]),
            subentry_id=msg["subentry_id"],
            subentry_type=msg["subentry_type"],
            title=msg["title"],
            unique_id=msg["unique_id"],
        )
        hass.config_entries.async_add_subentry(entry, subentry)
    else:
        hass.config_entries.async_update_subentry(
            entry, current, data=msg["data"], title=msg["title"]
        )
    reply = await _applied(hass, entry, modified, reload=False)
    return {**reply, "recreated": current is None}


_VERSION = {vol.Required("version"): int, vol.Required("minor_version"): int}

COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="stored_options_restore",
        schema={
            vol.Required("entry_id"): str,
            vol.Required("options"): dict,
            **_VERSION,
        },
        handler=_restore_options,
    ),
    ComponentCommand(
        name="stored_entry_recreate",
        schema={
            vol.Required("domain"): str,
            vol.Required("title"): str,
            vol.Required("options"): dict,
            **_VERSION,
        },
        handler=_recreate_entry,
    ),
    ComponentCommand(
        name="stored_subentry_restore",
        schema={
            vol.Required("entry_id"): str,
            vol.Required("subentry_id"): str,
            vol.Required("subentry_type"): str,
            vol.Required("title"): str,
            vol.Required("unique_id"): vol.Any(str, None),
            vol.Required("data"): dict,
            **_VERSION,
        },
        handler=_restore_subentry,
    ),
)
