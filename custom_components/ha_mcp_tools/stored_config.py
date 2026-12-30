"""Put stored config-entry options and subentry data back, for the server's backups.

A backup holds what Core stored: the options or data, and the config-entry
version they were stored under. What a form takes is the integration's own
business and need not look the same (a time-of-day helper stores
``after: {time: ...}`` for its form's ``after_time``), so a snapshot goes back
through ``hass.config_entries``, not through a form. Core migrates options of an
older version when it sets the entry up, as it does at startup.

A migration can read ``entry.data``, which no backup holds. An older version is
therefore only put back on an entry that keeps nothing but options, as Core's
helper flows do. For any other entry, and for a subentry whose entry has another
version now, the reply is ``version_changed`` and nothing is written. HA-MCP's
own entries are never written (``own_entry``): they run the server that asks.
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
    from collections.abc import Coroutine

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def stored_version(entry: ConfigEntry) -> dict[str, int]:
    """The version Core stored the entry's options and data under."""
    return {"version": entry.version, "minor_version": entry.minor_version}


def options_only(entry: ConfigEntry) -> bool:
    """Whether the options are all the entry holds, so that they recreate it."""
    return not (entry.data or entry.subentries or entry.unique_id)


def _version_of(entry: ConfigEntry) -> tuple[int, int]:
    return entry.version, entry.minor_version


def _refused(why: str) -> dict[str, Any]:
    return {"applied": False, "refused": why}


def _finish_as_flow(hass: HomeAssistant, entry: ConfigEntry, *, created: bool) -> None:
    """Do what the helper's own flow does beside storing the options: a group
    hides its members, a switch shown as something else hides the switch."""
    from homeassistant.config_entries import HANDLERS
    from homeassistant.data_entry_flow import AbortFlow
    from homeassistant.helpers.schema_config_entry_flow import SchemaConfigFlowHandler

    handler = HANDLERS.get(entry.domain)
    if handler is None or not issubclass(handler, SchemaConfigFlowHandler):
        return
    if not created:
        handler.async_options_flow_finished(hass, entry.options)
        return
    flow = handler()
    flow.hass, flow.handler = hass, entry.domain
    # time_date refuses a second entry like the one just added.
    with contextlib.suppress(AbortFlow):
        flow.async_config_flow_finished(entry.options)
    flow.async_config_entry_title(entry.options)


async def _set_up(
    hass: HomeAssistant,
    entry: ConfigEntry,
    modified_before: Any,
    setup: Coroutine[Any, Any, Any] | None,
) -> dict[str, Any]:
    """Run ``setup`` and describe the entry; one that takes longer than the
    reply can wait goes on, and the reply says so (``reload_pending``)."""
    from homeassistant.config_entries import ConfigEntryState

    task = None
    if setup is not None:
        task = hass.async_create_task(setup, f"{DOMAIN} restore {entry.title}")
    return {
        "applied": True,
        **await entry_after(entry, modified_before, task),
        "not_running": not entry.disabled_by
        and entry.state is not ConfigEntryState.LOADED,
    }


async def _applied(
    hass: HomeAssistant, entry: ConfigEntry, modified_before: Any, *, reload: bool
) -> dict[str, Any]:
    """Have the entry run with what was put back (an update listener reloads it
    itself) and describe it."""
    from homeassistant.config_entries import OperationNotAllowed

    async def set_up_again() -> None:
        # An entry Core cannot reload keeps the change for its next setup.
        with contextlib.suppress(OperationNotAllowed):
            await hass.config_entries.async_reload(entry.entry_id)

    setup = set_up_again() if reload or not entry.update_listeners else None
    return await _set_up(hass, entry, modified_before, setup)


def _stored_under(msg: dict[str, Any]) -> tuple[int, int]:
    return msg["version"], msg["minor_version"]


def _put_options(
    hass: HomeAssistant,
    entry: ConfigEntry,
    options: dict[str, Any],
    version: tuple[int, int],
) -> None:
    hass.config_entries.async_update_entry(
        entry, options=options, version=version[0], minor_version=version[1]
    )


async def _restore_options(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The snapshot's options and version on an existing entry. Options Core
    cannot migrate are taken back off (``migration_failed``)."""
    from homeassistant.config_entries import ConfigEntryState

    entry = hass.config_entries.async_get_known_entry(msg["entry_id"])
    if entry.domain == DOMAIN:
        return _refused("own_entry")
    stored, current = _stored_under(msg), _version_of(entry)
    if not (stored == current or (stored < current and options_only(entry))):
        return _refused("version_changed")
    options, modified = dict(entry.options), entry.modified_at
    _put_options(hass, entry, msg["options"], stored)
    reply = await _applied(hass, entry, modified, reload=stored != current)
    if entry.state is ConfigEntryState.MIGRATION_ERROR:
        # Core does not reload an entry in this state.
        _put_options(hass, entry, options, current)
        return _refused("migration_failed")
    _finish_as_flow(hass, entry, created=False)
    # A disabled entry keeps the older version until it is enabled.
    return {**reply, "migrated": _version_of(entry) != stored}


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
    reply = await _set_up(hass, entry, None, hass.config_entries.async_add(entry))
    if entry.state is ConfigEntryState.MIGRATION_ERROR:
        await hass.config_entries.async_remove(entry.entry_id)
        return _refused("migration_failed")
    _finish_as_flow(hass, entry, created=True)
    return {**reply, "migrated": _version_of(entry) != _stored_under(msg)}


async def _restore_subentry(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The snapshot's data, title and unique id on a subentry, or the deleted
    subentry under its own id again."""
    from homeassistant.config_entries import ConfigSubentry
    from homeassistant.data_entry_flow import AbortFlow

    entry = hass.config_entries.async_get_known_entry(msg["entry_id"])
    if entry.domain == DOMAIN:
        return _refused("own_entry")
    if _version_of(entry) != _stored_under(msg):
        return _refused("version_changed")
    modified = entry.modified_at
    current = entry.subentries.get(msg["subentry_id"])
    try:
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
                entry,
                current,
                data=msg["data"],
                title=msg["title"],
                unique_id=msg["unique_id"],
            )
    except AbortFlow as err:
        # Raised before anything is written: another subentry has the unique id.
        return _refused(err.reason)
    return await _applied(hass, entry, modified, reload=False)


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
