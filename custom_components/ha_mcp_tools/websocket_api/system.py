"""System commands: info, system snapshot, server entry, diagnose."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from .. import template_diagnose
from ..const import (
    COMPONENT_VERSION,
    CONF_ENTRY_TYPE,
    DOMAIN,
    ENTRY_TYPE_SERVER,
)
from .constants import (
    CAPABILITIES,
    LIMITS,
    SCHEMA_VERSION,
)
from .registry import (
    _all_entity_entries,
    _entity_partial_dict,
    _enum_value,
    _iso,
    _iter_config_entries,
    _iter_states,
    _mapping_values,
    _plainify,
    _resolve_registries,
    _safe,
    _state_as_dict,
)


async def _template_diagnose_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Async pre-step for ``template_diagnose``: the guarded in-process render."""
    return {
        "diagnosis": await template_diagnose.async_diagnose(
            hass,
            msg["template"],
            msg.get("variables"),
            msg["strict"],
            msg["timeout"],
        )
    }


def _do_template_diagnose(
    hass: HomeAssistant, params: dict[str, Any], *, diagnosis: dict[str, Any]
) -> dict[str, Any]:
    """Return the diagnosis :func:`_template_diagnose_prep` produced."""
    return diagnosis


# =============================================================================
# ha_mcp_tools/info
# =============================================================================
def do_info(hass: HomeAssistant | None = None) -> dict[str, Any]:
    """Return the handshake payload.

    ``timezone`` (``hass.config.time_zone``) is an additive field consumers
    detect by presence — it carries NO capability entry and does NOT bump
    ``schema_version``. ``hass`` is optional (defaulting to ``None`` so a direct
    ``do_info()`` still works for callers that only need the static handshake);
    when absent, it degrades to ``None``.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "component_version": COMPONENT_VERSION,
        "capabilities": list(CAPABILITIES),
        "limits": dict(LIMITS),
        "timezone": _config_time_zone(hass),
    }


def _config_time_zone(hass: HomeAssistant | None) -> str | None:
    """``hass.config.time_zone`` as a string, guarded against a hass-less call."""
    config = getattr(hass, "config", None)
    tz = getattr(config, "time_zone", None)
    return tz if isinstance(tz, str) and tz else None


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
    * ``issues`` — the issues ``repairs/list_issues`` lists (``_snapshot_issues``);
      no server caller asks for them today.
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
        _snapshot_issues(hass) if params.get("include_issues", True) else []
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


def _snapshot_issues(hass: HomeAssistant) -> list[dict[str, Any]]:
    """The issues HA core's ``repairs/list_issues`` lists, with its fields.

    Like ``ws_list_issues``, it skips inactive entries (the stubs a restart
    reloads until the integration raises the issue again) and the ones the
    registry hides (``async_is_hidden``: its config entry is disabled).
    ``ignored`` is derived from ``dismissed_version``, as core's list does.
    """
    registry = _safe(ir.async_get, hass)
    issues = getattr(registry, "issues", None) if registry is not None else None
    out: list[dict[str, Any]] = []
    for issue in _mapping_values(issues):
        if getattr(issue, "active", True) is False or registry.async_is_hidden(issue):
            continue
        dismissed = getattr(issue, "dismissed_version", None)
        out.append(
            {
                "issue_id": getattr(issue, "issue_id", None),
                "domain": getattr(issue, "domain", None),
                "severity": _enum_value(getattr(issue, "severity", None)),
                "translation_key": getattr(issue, "translation_key", None),
                "translation_placeholders": _plainify(
                    getattr(issue, "translation_placeholders", None)
                ),
                "ignored": dismissed is not None,
                "dismissed_version": dismissed,
                "is_fixable": getattr(issue, "is_fixable", None),
                "breaks_in_ha_version": getattr(issue, "breaks_in_ha_version", None),
                "created": _iso(getattr(issue, "created", None)),
                "issue_domain": getattr(issue, "issue_domain", None),
                "learn_more_url": getattr(issue, "learn_more_url", None),
            }
        )
    return out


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
