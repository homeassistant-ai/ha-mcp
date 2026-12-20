"""System commands: system snapshot, server entry, diagnose."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant

from .. import template_diagnose
from ..component_command import ComponentCommand
from ..const import (
    CONF_ENTRY_TYPE,
    DOMAIN,
    ENTRY_TYPE_SERVER,
)
from .overview import _overview_repairs
from .registry import (
    _all_entity_entries,
    _entity_partial_dict,
    _enum_value,
    _iter_config_entries,
    _iter_states,
    _resolve_registries,
    _state_as_dict,
)


async def _template_diagnose(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Run the guarded in-process render."""
    return await template_diagnose.async_diagnose(
        hass,
        msg["template"],
        msg.get("variables"),
        msg["strict"],
        msg["timeout"],
    )


# =============================================================================
# ha_mcp_tools/system_snapshot
# =============================================================================
def _do_system_snapshot(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """One consistent synchronous pass over the live objects the health path reads.

    ``{config_entries: [...], issues: [...], entities: [...], states: [...]}`` —
    every section read from the live in-memory objects in a SINGLE synchronous
    handler call, which is the point: it collapses the server's former 3x
    ``config_entries/get`` fetches (a TOCTOU where entries changed mid-read) into
    one coherent snapshot. ``include_*`` flags gate each section; a disabled
    section is an empty list (present, so the consumer need not special-case a
    missing key).

    * ``config_entries`` — identity fields only (``entry_id`` / ``domain`` /
      ``title`` / ``state`` / ``source`` / ``disabled_by``); the health view does
      not need ``options`` / ``subentries`` (and skipping them avoids the secret
      scrub here).
    * ``issues`` — the ``_overview_repairs`` slice, reused verbatim.
    * ``entities`` — the ``registry_lookup`` row shape (``as_partial_dict``).
    * ``states`` — ``State.as_dict()`` per state, with the live ``last_reported``.
    """
    view = _resolve_registries(hass)
    result: dict[str, Any] = {}
    result["config_entries"] = (
        [_config_entry_identity_row(e) for e in _iter_config_entries(hass)]
        if params.get("include_config_entries", True)
        else []
    )
    result["issues"] = (
        _overview_repairs(hass) if params.get("include_issues", True) else []
    )
    result["entities"] = (
        [
            row
            for row in (_entity_partial_dict(e) for e in _all_entity_entries(view))
            if row is not None
        ]
        if params.get("include_entities", True)
        else []
    )
    result["states"] = (
        _snapshot_states(hass) if params.get("include_states", True) else []
    )
    return result


def _config_entry_identity_row(entry: Any) -> dict[str, Any]:
    """Identity-only config-entry row for the health snapshot (no options/subentries)."""
    return {
        "entry_id": getattr(entry, "entry_id", None),
        "domain": getattr(entry, "domain", None),
        "title": getattr(entry, "title", None),
        "state": _enum_value(getattr(entry, "state", None)),
        "source": getattr(entry, "source", None),
        "disabled_by": _enum_value(getattr(entry, "disabled_by", None)),
    }


def _snapshot_states(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Every live state as ``State.as_dict()``, with the live ``last_reported``."""
    out: list[dict[str, Any]] = []
    for state in _iter_states(hass):
        if not getattr(state, "entity_id", None):
            continue
        as_dict = _state_as_dict(state)
        if as_dict is not None:
            out.append(as_dict)
    return out


# =============================================================================
# ha_mcp_tools/server_entry
# =============================================================================
def _find_server_config_entry(hass: HomeAssistant) -> Any | None:
    """Return the component's OWN server config entry, or ``None`` if absent.

    Picks the single ``DOMAIN`` entry stamped with
    ``entry.data[CONF_ENTRY_TYPE] == ENTRY_TYPE_SERVER`` (the
    data-minimization exception documented under ``server_entry`` in the
    package docstring). Shared by every server-entry
    reader in this package, so all discriminate the entry identically.
    """
    for entry in _iter_config_entries(hass):
        if getattr(entry, "domain", None) != DOMAIN:
            continue
        if _entry_marker_type(entry) != ENTRY_TYPE_SERVER:
            continue
        return entry
    return None


def _do_server_entry(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return the identity of the integration's server entry for admin tools."""
    entry = _find_server_config_entry(hass)
    return {"entry_id": getattr(entry, "entry_id", None)}


def _entry_marker_type(entry: Any) -> Any:
    """Read ONLY ``entry.data[CONF_ENTRY_TYPE]`` — the entry-type marker key."""
    data = getattr(entry, "data", None)
    if isinstance(data, Mapping):
        return data.get(CONF_ENTRY_TYPE)
    return None


# Match the render time limit on ha_eval_template.
TEMPLATE_DIAGNOSE_MAX_TIMEOUT = 60.0


async def _system_snapshot(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_system_snapshot(hass, msg)


async def _server_entry(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_server_entry(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="system_snapshot",
        schema={
            vol.Optional("include_states", default=True): bool,
            vol.Optional("include_entities", default=True): bool,
            vol.Optional("include_issues", default=True): bool,
            vol.Optional("include_config_entries", default=True): bool,
        },
        handler=_system_snapshot,
        capability="system_snapshot",
    ),
    ComponentCommand(
        name="server_entry",
        schema={},
        handler=_server_entry,
        capability="server_entry",
    ),
    ComponentCommand(
        name="template_diagnose",
        schema={
            vol.Required("template"): str,
            vol.Optional("variables"): dict,
            vol.Optional("strict", default=False): bool,
            vol.Optional("timeout", default=3.0): vol.All(
                vol.Coerce(float), vol.Range(min=0.1, max=TEMPLATE_DIAGNOSE_MAX_TIMEOUT)
            ),
        },
        handler=_template_diagnose,
        capability="template_diagnose",
    ),
)
