"""Config-body and helper search surfaces for ``ha_mcp_tools/search``."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.core import HomeAssistant

from ..helper_collections import collection_owner, storage_helper_domains
from .constants import (
    ENTITY_COMPONENTS_KEY,
    FLOW_HELPER_DOMAINS,
    MAX_BODY_BYTES,
)
from .flow_domains import OPTIONS_WITHHELD_CUSTOM
from .registry import (
    _iter_config_entries,
    _iter_states,
    _plainify,
    _reg_entity,
    _reg_entity_id,
    _RegistryView,
)
from .search_sources import core_matches
from .secrets import _scrub_secret_values


def contains(data: Any, query_lower: str, secret_values: frozenset[str]) -> bool:
    """Whether a key or value anywhere in ``data`` contains the query.

    A string equal to a resolved ``!secret`` never matches, so a search cannot
    confirm a guessed secret.
    """
    if isinstance(data, Mapping):
        return any(
            query_lower in str(key).lower()
            or contains(value, query_lower, secret_values)
            for key, value in data.items()
        )
    if isinstance(data, (list, tuple)):
        return any(contains(item, query_lower, secret_values) for item in data)
    if data is None or (isinstance(data, str) and data in secret_values):
        return False
    return query_lower in str(data).lower()


# --- Config surfaces (automation/script/scene) -------------------------------
_ID_KEYS = {"automation": "id", "script": "script_id", "scene": "scene_id"}


def search_config_surface(
    hass: HomeAssistant,
    domain: str,
    query_lower: str,
    *,
    match_all: bool,
    partial_reasons: list[str],
    diagnostics: dict[str, int],
    include_config: bool,
    saved_bodies: dict[str, dict[str, Any]] | None,
    references: set[str],
    configs: Mapping[str, dict[str, Any]],
    secret_values: frozenset[str] = frozenset(),
    omit: Callable[[Any], bool] | None = None,
) -> list[dict[str, Any]]:
    """One config domain's loaded entities that the query finds: by name as
    Core's name search finds them, or by text in ``configs``, the
    configurations Core returns (searched, not emitted).

    An entity in ``references`` (Core's Related set) is listed even when its
    text does not match.

    ``omit`` is the enforcing search's test for a record that names a hidden
    entity (``hidden_reference._hidden_reference_test``); such a record is left
    out. It also reads the running configuration, which holds the entities a
    blueprint names itself; Core returns only the blueprint's inputs.
    """
    component = hass.data.get(domain) if getattr(hass, "data", None) else None
    entities = getattr(component, "entities", None)
    if entities is None:
        diagnostics["config_components_inaccessible"] = (
            diagnostics.get("config_components_inaccessible", 0) + 1
        )
        return []

    named = set() if match_all else set(core_matches(hass, query_lower, domain, False))
    results: list[dict[str, Any]] = []
    for entity in entities:
        entity_id = entity.entity_id
        config = configs.get(entity_id)
        match_in_name = entity_id in named
        match_in_config = not match_all and contains(config, query_lower, secret_values)
        if not (
            match_all or match_in_name or match_in_config or entity_id in references
        ):
            continue
        state = hass.states.get(entity_id)
        name = state.name if state else entity_id
        item_id = entity.unique_id or (config or {}).get("id")
        # Search matches the running configuration. Return the editor's saved
        # definition by ID; Core can normalize action syntax during loading.
        body = saved_bodies.get(str(item_id)) if saved_bodies and item_id else None
        running = getattr(entity, "raw_config", None)
        if omit is not None and omit((entity_id, name, config, running, body)):
            continue

        rec: dict[str, Any] = {
            "entity_id": entity_id,
            _ID_KEYS[domain]: str(item_id) if item_id is not None else None,
            "friendly_name": name,
            "match_in_name": match_in_name,
            "match_in_config": match_in_config,
            "match_in_references": entity_id in references,
        }
        if include_config:
            if saved_bodies is not None and body is None:
                rec["config_hint"] = (
                    "Search could not find a saved editor definition for this match. "
                    "For a YAML package, use ha_config_get_yaml on the package file "
                    "if that tool is available."
                )
            if body is not None and _too_large(body):
                partial_reasons.append(f"{domain} {entity_id} body omitted (too large)")
                body = None
            rec["config"] = _scrub_secret_values(body, secret_values) or None
        results.append(rec)
    return results


def _too_large(config_dict: dict[str, Any]) -> bool:
    """Rough guard so a huge body never balloons a single WS frame."""
    try:
        return len(repr(config_dict)) > MAX_BODY_BYTES
    except Exception:  # pragma: no cover - defensive  # noqa: BLE001
        return False


# --- Helpers surface ---------------------------------------------------------
def _stored_helpers(
    hass: HomeAssistant, view: _RegistryView, domains: Iterable[str]
) -> dict[str, list[tuple[dict[str, Any], str, str | None]]]:
    """Each domain's stored helpers, read from Core's own storage collection.

    The stock ``<domain>/list`` handler sends ``storage_collection.async_items()``,
    so these are its items. Each comes with its id and its entity's entity_id
    from the registry. A domain whose collection does not resolve is absent.
    """
    stored: dict[str, list[tuple[dict[str, Any], str, str | None]]] = {}
    for domain in domains:
        owner = collection_owner(hass, domain)
        if owner is None:
            continue
        try:
            items = list(owner.storage_collection.async_items())
        except Exception:  # pragma: no cover - defensive  # noqa: BLE001
            continue
        stored[domain] = [
            (dict(item), str(item["id"]), _reg_entity_id(view, domain, str(item["id"])))
            for item in items
            if isinstance(item, Mapping) and item.get("id") is not None
        ]
    return stored


def _entity_configs(hass: HomeAssistant, domains: Iterable[str]) -> dict[str, Any]:
    """Map ``entity_id`` -> the ``_config`` its entity was built from.

    For a helper outside the storage (a YAML zone, the home zone) this is the
    config it was defined with. The domain's ``EntityComponent`` is in
    ``hass.data['entity_components'][domain]``. All access is getattr-guarded.
    """
    configs: dict[str, Any] = {}
    data = getattr(hass, "data", None)
    if not isinstance(data, Mapping):
        return configs
    instances = data.get(ENTITY_COMPONENTS_KEY)
    for domain in domains:
        component = (
            instances.get(domain) if isinstance(instances, Mapping) else None
        ) or data.get(domain)
        entities = getattr(component, "entities", None)
        if entities is None:
            continue
        try:
            entity_list = list(entities)
        except Exception:  # pragma: no cover - defensive  # noqa: BLE001
            continue
        for entity in entity_list:
            entity_id = getattr(entity, "entity_id", None)
            raw = getattr(entity, "_config", None)
            if entity_id and isinstance(raw, dict):
                configs[entity_id] = dict(raw)
    return configs


def _helper_bodies(
    hass: HomeAssistant, view: _RegistryView, domains: Iterable[str]
) -> dict[str, Any]:
    """Map helper ``entity_id`` -> its config: the stored item, else the
    ``_config`` of a helper outside the storage. A helper with neither has no
    entry; the caller falls back to its state attributes."""
    bodies = _entity_configs(hass, domains)
    for rows in _stored_helpers(hass, view, domains).values():
        for item, _item_id, entity_id in rows:
            if entity_id:
                bodies[entity_id] = item
    return bodies


def _search_helpers(
    hass: HomeAssistant,
    view: _RegistryView,
    query_lower: str,
    *,
    match_all: bool,
    include_config: bool,
    references: set[str],
    secret_values: frozenset[str] = frozenset(),
    flow_domains: frozenset[str] = FLOW_HELPER_DOMAINS,
    custom_domains: frozenset[str] = frozenset(),
    omit: Callable[[Any], bool] | None = None,
) -> list[dict[str, Any]]:
    """Index collection helpers (states) + flow helpers (config-entry options),
    plus the YAML groups and persons in ``references`` (Core's Related set),
    as ``kind: "reference"``. A helper Core relates that is already listed,
    such as a UI group by its config entry, is marked ``match_in_references``.

    An entry of a custom-only domain is matched on its title only and emitted with
    ``config: None`` and ``options_withheld`` (see
    ``flow_domains._flow_helper_domains``). ``omit`` leaves out a helper that
    names a hidden entity (see :func:`search_config_surface`).
    """
    results: list[dict[str, Any]] = []

    # Collection helpers: entities in the state machine, matched on entity_id /
    # friendly_name AND the searchable config body. That body is the stored
    # helper (a schedule's weekday blocks, an input_select's stored ``options``
    # + ``initial``, …), falling back to the live state attributes for a helper
    # with no config (see _helper_bodies). The name still comes from the CURRENT
    # friendly_name, not the creation-time storage name.
    collection_domains = storage_helper_domains(hass)
    bodies = _helper_bodies(hass, view, collection_domains)
    named = (
        set() if match_all else set(core_matches(hass, query_lower, "entity", False))
    )
    for state in _iter_states(hass):
        entity_id = getattr(state, "entity_id", "") or ""
        domain = entity_id.split(".")[0] if "." in entity_id else ""
        if domain not in collection_domains:
            continue
        attrs = getattr(state, "attributes", None) or {}
        name = attrs.get("friendly_name", entity_id)
        object_id = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
        stored = bodies.get(entity_id)
        if stored is not None:
            body = _plainify(stored)
        else:
            body = dict(attrs) if isinstance(attrs, Mapping) else {}
        match_in_name = entity_id in named
        match_in_config = not match_all and contains(body, query_lower, secret_values)
        if not (match_all or match_in_name or match_in_config):
            continue
        if omit is not None and omit((entity_id, name, body)):
            continue
        results.append(
            {
                "entity_id": entity_id,
                "helper_type": domain,
                "object_id": object_id,
                "name": name,
                "kind": "collection",
                "match_in_name": match_in_name,
                "match_in_config": match_in_config,
                "match_in_references": False,
                **({"config": body or None} if include_config else {}),
            }
        )

    results.extend(
        _search_flow_helpers(
            hass,
            query_lower,
            match_all=match_all,
            include_config=include_config,
            secret_values=secret_values,
            flow_domains=flow_domains,
            custom_domains=custom_domains,
            omit=omit,
        )
    )
    listed = {
        key: rec
        for rec in results
        for key in (rec.get("entity_id"), rec.get("entry_id"))
        if key is not None
    }
    for entity_id in references:
        reg = _reg_entity(view, entity_id)
        rec = listed.get(entity_id) or listed.get(getattr(reg, "config_entry_id", None))
        if rec is not None:
            rec["match_in_references"] = True
            continue
        state = hass.states.get(entity_id)
        name = state.name if state else entity_id
        if omit and omit((entity_id, name, state.attributes if state else {})):
            continue
        results.append(
            {
                "entity_id": entity_id,
                "name": name,
                "helper_type": entity_id.partition(".")[0],
                "kind": "reference",
                "match_in_name": False,
                "match_in_config": False,
                "match_in_references": True,
                **({"config": None} if include_config else {}),
            }
        )
    return results


def _search_flow_helpers(
    hass: HomeAssistant,
    query_lower: str,
    *,
    match_all: bool,
    include_config: bool,
    secret_values: frozenset[str],
    flow_domains: frozenset[str],
    custom_domains: frozenset[str],
    omit: Callable[[Any], bool] | None,
) -> list[dict[str, Any]]:
    """Index flow helpers: config entries, options + title ONLY, never data."""
    results: list[dict[str, Any]] = []
    for entry in _iter_config_entries(hass):
        domain = getattr(entry, "domain", None)
        if domain not in flow_domains:
            continue
        title = getattr(entry, "title", None) or ""
        # ``ConfigEntry.options`` is a ``MappingProxyType`` in live HA, not a
        # ``dict``; the old ``isinstance(..., dict)`` guard silently dropped it to
        # ``{}``, so a flow helper's body (a template's ``state``, a group's
        # members, …) was never indexed and ``match_in_config`` could never fire.
        # Accept any ``Mapping`` so the persisted options are searchable and
        # emittable under ``include_config`` — except a custom-only domain's,
        # which stay unread (see ``_flow_helper_domains``).
        raw_options = getattr(entry, "options", None)
        options = (
            dict(raw_options)
            if isinstance(raw_options, Mapping) and domain not in custom_domains
            else {}
        )
        entry_id = getattr(entry, "entry_id", None)
        match_in_name = not match_all and query_lower in title.lower()
        match_in_config = not match_all and contains(
            options, query_lower, secret_values
        )
        if not (match_all or match_in_name or match_in_config):
            continue
        if omit is not None and omit((title, options)):
            continue
        record: dict[str, Any] = {
            "helper_type": domain,
            "entry_id": entry_id,
            "name": title,
            "kind": "flow",
            "match_in_name": match_in_name,
            "match_in_config": match_in_config,
            "match_in_references": False,
        }
        if include_config:
            # Data minimization: options only, never entry.data. A custom
            # domain's are empty here.
            record["config"] = (
                _scrub_secret_values(_plainify(options), secret_values) or None
            )
        if domain in custom_domains:
            record["options_withheld"] = OPTIONS_WITHHELD_CUSTOM
        results.append(record)
    return results
