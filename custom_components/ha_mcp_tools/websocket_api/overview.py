"""The ``helpers_list``, ``overview`` and ``states`` read commands."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..component_command import ComponentCommand
from ..stored_config import options_only, stored_version
from .constants import FLOW_HELPER_DOMAINS
from .flow_domains import OPTIONS_WITHHELD_CUSTOM, _flow_helper_domains
from .registries import _area_row
from .registry import (
    _all_area_entries,
    _all_entity_entries,
    _call_no_arg,
    _composed_entity_name,
    _current_friendly_name,
    _entities_by_config_entry,
    _entity_partial_dict,
    _iter_config_entries,
    _plainify,
    _reg_name,
    _RegistryView,
    _resolve_registries,
    _state_as_dict,
    _state_get,
)
from .secrets import _load_secret_scrub, _scrub_secret_values
from .system import _snapshot_states


# =============================================================================
# ha_mcp_tools/helpers_list
# =============================================================================
def do_helpers_list(
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    secret_values: frozenset[str] = frozenset(),
    secret_scrub_degraded: bool = False,
    flow_domains: frozenset[str] = FLOW_HELPER_DOMAINS,
    custom_domains: frozenset[str] = frozenset(),
    helper_flows_degraded: bool = False,
) -> dict[str, Any]:
    """List flow helpers from their config entries, for the server's backups.

    ``options`` come straight from ``ConfigEntry.options`` (``None`` with
    ``options_withheld`` for a custom-only domain; see
    :func:`_flow_helper_domains`) — no OptionsFlow start/abort dance, and NEVER
    ``entry.data`` (integration credentials). A failed loader read sets top-level
    ``helper_flows_degraded: true`` and leaves custom-only domains out. Every
    record carries the CURRENT entity_id + display name from the entity registry.

    ``options`` share the credential-bearing exposure class of
    ``config_entries``'s ``options`` (a flow helper IS a config entry), so they pass
    through the SAME best-effort resolved-``!secret`` scrub — a
    present-but-unreadable ``secrets.yaml`` degrades the scrub to a no-op and sets
    ``secret_scrub_degraded: true`` (present ONLY when degraded).

    ``covered_types`` names the flow domains read: for a requested helper_type
    outside it, an empty ``helpers`` list means "cannot enumerate", NOT "none
    exist".
    """
    requested = params.get("helper_types")
    type_filter = frozenset(requested) if requested else None
    helpers = _flow_helpers_list(
        hass,
        _resolve_registries(hass),
        type_filter,
        secret_values,
        flow_domains,
        custom_domains,
    )
    result: dict[str, Any] = {
        "helpers": helpers,
        "count": len(helpers),
        "covered_types": sorted(flow_domains),
    }
    if secret_scrub_degraded:
        result["secret_scrub_degraded"] = True
    if helper_flows_degraded:
        result["helper_flows_degraded"] = True
    return result


async def _helpers_list_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Async pre-step for ``helpers_list``: load the secret-scrub set off the loop
    and ask Core which domains are helper flows (:func:`_flow_helper_domains`).

    The blocking ``secrets.yaml`` read runs in the executor via
    :meth:`hass.async_add_executor_job`, keeping :func:`do_helpers_list` a pure
    in-memory read. See :func:`_load_secret_scrub`.
    """
    values, degraded = await hass.async_add_executor_job(_load_secret_scrub, hass)
    return {
        "secret_values": values,
        "secret_scrub_degraded": degraded,
        **await _flow_helper_domains(hass),
    }


def _flow_helpers_list(
    hass: HomeAssistant,
    view: _RegistryView,
    type_filter: frozenset[str] | None,
    secret_values: frozenset[str] = frozenset(),
    flow_domains: frozenset[str] = FLOW_HELPER_DOMAINS,
    custom_domains: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Flow (config-entry-backed) helpers — options + title + entry_id, never data.

    ``options`` is passed through the same resolved-``!secret`` scrub
    ``config_entries`` applies (a flow helper is a config entry, so its ``options``
    share the same exposure class); an empty ``secret_values`` is a no-op. An entry
    of a custom-only domain is emitted with ``options: None`` and
    ``options_withheld`` (see :func:`_flow_helper_domains`).
    """
    out: list[dict[str, Any]] = []
    entity_by_entry = _entities_by_config_entry(view)
    for entry in _iter_config_entries(hass):
        domain = getattr(entry, "domain", None)
        if domain not in flow_domains:
            continue
        if type_filter is not None and domain not in type_filter:
            continue
        entry_id = getattr(entry, "entry_id", None)
        title = getattr(entry, "title", None) or ""
        raw_options = getattr(entry, "options", None)
        options: dict[str, Any] | None = None
        if domain not in custom_domains:
            options = (
                _scrub_secret_values(_plainify(dict(raw_options)), secret_values)
                if isinstance(raw_options, Mapping)
                else {}
            )
        reg = entity_by_entry.get(entry_id)
        entity_id = getattr(reg, "entity_id", None) if reg is not None else None
        name = _reg_name(reg) or _current_friendly_name(hass, entity_id, title)
        record: dict[str, Any] = {
            "helper_type": domain,
            "kind": "flow",
            "entry_id": entry_id,
            "entity_id": entity_id,
            "name": str(name) if name else title,
            "storage_id": entry_id,
            # Data minimization: options only, never entry.data.
            "options": options,
        }
        if options is None:
            record["options_withheld"] = OPTIONS_WITHHELD_CUSTOM
        else:
            # What a restore needs beside the options (``stored_config``).
            record["stored"] = {
                "title": title,
                "options_only": options_only(entry),
                **stored_version(entry),
            }
        out.append(record)
    return out


# =============================================================================
# ha_mcp_tools/overview
# =============================================================================
def _do_overview(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return the in-process reads the server's overview assembles.

    ``states`` are Core's ``State.as_dict()`` with the live ``last_reported``,
    ``entity_registry`` rows are Core's ``as_partial_dict`` plus the name Core
    composes (``full_name``) and the area Core resolves (``effective_area_id``),
    ``area_registry`` rows are Core's ``AreaEntry.json_fragment``. ``services``
    names each domain's services only. The server reads the rest of the overview
    apart: config (REST ``/api/config``) and notifications from Core itself, the
    URLs in use and the repairs from Core's ``config__get_core_config`` and
    ``repairs__get_issues`` (``ha_mcp_tools/llm_tool_call``), the repairs'
    ``statistics_issue`` from ``ha_mcp_tools/statistics_issues``, and
    ``ai_insights`` and ``home_summaries`` from ``ha_mcp_tools/overview_insights``.
    """
    view = _resolve_registries(hass)
    return {
        "states": _snapshot_states(hass),
        "services": _overview_services(hass),
        "entity_registry": _overview_entity_registry(view),
        "area_registry": [_area_row(a) for a in _all_area_entries(view)],
    }


def _overview_services(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Service catalog in the ``client.get_services()`` list shape.

    The consumer's ``_build_service_stats`` reads only the per-domain service
    *names*, so each service maps to an empty dict — keeps the frame small while
    preserving the ``{domain, services: {name: {...}}}`` structure.
    """
    services = _call_no_arg(getattr(hass, "services", None), "async_services")
    if not isinstance(services, Mapping):
        return []
    out: list[dict[str, Any]] = []
    for domain, svcs in services.items():
        names = list(svcs.keys()) if isinstance(svcs, Mapping) else []
        out.append({"domain": domain, "services": {name: {} for name in names}})
    return out


def _overview_entity_registry(view: _RegistryView) -> list[dict[str, Any]]:
    """Core's entity registry rows with the composed name and effective area."""
    out: list[dict[str, Any]] = []
    for entry in _all_entity_entries(view):
        row = _entity_partial_dict(entry)
        if row is None:
            continue
        out.append(
            {
                **row,
                "full_name": _composed_entity_name(view, entry),
                "effective_area_id": er.async_get_effective_area_id(view.hass, entry),
            }
        )
    return out


# =============================================================================
# ha_mcp_tools/states
# =============================================================================
def _do_states(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return each requested entity's state body + a ``missing`` list.

    ``hass.states.get(id)`` is a pure O(1) in-memory dict read. The body is
    Core's ``State.as_dict()``, the REST ``/api/states/<id>`` serialization, with
    the live ``last_reported`` (see ``_state_as_dict``). It is never
    ``_plainify``'d: ``_plainify``'s ``str()`` would render a datetime with a
    space separator where both REST and WS use ``isoformat``'s ``T``. State bodies carry no ``!secret`` plaintext. No per-frame guard:
    each id is one in-memory read and the reply grows only with the caller's own id
    list; its bodies hold the states ``overview`` already returns for every entity
    at once.
    """
    entity_ids = params.get("entity_ids") or []
    states: dict[str, Any] = {}
    missing: list[str] = []
    for entity_id in entity_ids:
        state = _state_get(hass, entity_id)
        if state is None:
            missing.append(entity_id)
            continue
        as_dict = _state_as_dict(state)
        if as_dict is None:
            # A live state that could not be serialized (core drift) goes to
            # ``missing`` rather than emitting a null state indistinguishable from
            # a real value — the server maps ``missing`` onto its per-id contract.
            missing.append(entity_id)
            continue
        states[entity_id] = as_dict
    return {"states": states, "missing": missing}


async def _overview(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_overview(hass, msg)


async def _helpers_list(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return do_helpers_list(hass, msg, **await _helpers_list_prep(hass, msg))


async def _states(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_states(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="overview",
        schema={},
        handler=_overview,
    ),
    ComponentCommand(
        name="helpers_list",
        schema={
            vol.Optional("helper_types"): [str],
        },
        handler=_helpers_list,
    ),
    ComponentCommand(
        name="states",
        schema={
            vol.Required("entity_ids"): [str],
        },
        handler=_states,
    ),
)
