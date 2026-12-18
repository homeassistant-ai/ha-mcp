"""Config-body and helper search surfaces for ``ha_mcp_tools/search``."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from homeassistant.components.websocket_api import DOMAIN as WS_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.loader import IntegrationNotLoaded, async_get_loaded_integration

from ..helper_collections import collection_owner
from .constants import (
    ENTITY_COMPONENTS_KEY,
    FLOW_HELPER_DOMAINS,
    MAX_BODY_BYTES,
    SEARCH_TYPE_SCENE,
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
from .search_score import _config_score
from .secrets import _scrub_secret_values


# --- Config surfaces (automation/script/scene) -------------------------------
def search_config_surface(
    hass: HomeAssistant,
    view: _RegistryView,
    domain: str,
    query_lower: str,
    *,
    match_all: bool,
    exact: bool,
    partial_reasons: list[str],
    diagnostics: dict[str, int],
    saved_bodies: dict[str, dict[str, Any]] | None,
    references: set[str],
    secret_values: frozenset[str] = frozenset(),
    scene_configs: Mapping[str, dict[str, Any]] | None = None,
    omit: Callable[[Any], bool] | None = None,
) -> list[dict[str, Any]]:
    """Score one config domain's loaded entities (raw_config indexed, not emitted for YAML).

    A scene is matched on ``scene_configs``, Core's configuration of it; one
    without is matched on its entity ID and name.

    An entity in ``references`` (Core's Related set) is listed even when its
    text does not match.

    ``omit`` is the enforcing search's test for a record that names a hidden
    entity (``hidden_reference._hidden_reference_test``); such a record is left out.
    """
    component = hass.data.get(domain) if getattr(hass, "data", None) else None
    entities = getattr(component, "entities", None)
    if entities is None:
        diagnostics["config_components_inaccessible"] = (
            diagnostics.get("config_components_inaccessible", 0) + 1
        )
        return []

    name_key = "name" if domain == SEARCH_TYPE_SCENE else "alias"
    results: list[dict[str, Any]] = []
    for entity in entities:
        entity_id = getattr(entity, "entity_id", None)
        if not entity_id:
            continue
        name, item_id, config_dict = _extract_config(domain, entity, scene_configs)

        if match_all:
            score: int | None = 100
            match_in_name = False
            match_in_config = False
        else:
            scored = _config_score(
                query_lower,
                entity_id,
                name,
                config_dict,
                exact=exact,
                secret_values=secret_values,
            )
            if scored is None and entity_id not in references:
                continue
            score, match_in_name, match_in_config = scored or (100, False, False)
        # Search matches the running configuration. Return the editor's saved
        # definition by ID; Core can normalize action syntax during loading.
        config_out = saved_bodies.get(item_id) if saved_bodies and item_id else None
        if omit is not None and omit((entity_id, name, config_dict, config_out)):
            continue

        missing_editor_body = saved_bodies is not None and config_out is None
        if config_out is not None:
            if _too_large(config_out):
                partial_reasons.append(f"{domain} {entity_id} body omitted (too large)")
                config_out = None
            else:
                config_out = _scrub_secret_values(config_out, secret_values)

        rec: dict[str, Any] = {
            "id": item_id,
            "entity_id": entity_id,
            name_key: name,
            "score": score,
            "match_in_name": match_in_name,
            "match_in_config": match_in_config,
            "match_in_references": entity_id in references,
            "config": config_out,
        }
        if missing_editor_body:
            rec["config_hint"] = (
                "Search could not find a saved editor definition for this match. "
                "For a YAML package, use ha_config_get_yaml on the package file "
                "if that tool is available."
            )
        results.append(rec)
    return results


def _extract_config(
    domain: str, entity: Any, scene_configs: Mapping[str, dict[str, Any]] | None
) -> tuple[str, str | None, dict[str, Any] | None]:
    """Return (display_name, item_id, config_dict) for a config entity.

    Uses defensive getattr because the exact accessor can drift across core
    versions: automation/script expose ``raw_config``. A scene's
    ``config_dict`` is its configuration from Core's ``scene__get_config``
    tool, used for matching only, never sent (see :func:`search_config_surface`).
    """
    entity_id = getattr(entity, "entity_id", "") or ""
    name = getattr(entity, "name", None) or entity_id
    unique_id = getattr(entity, "unique_id", None)

    if domain == SEARCH_TYPE_SCENE:
        config_dict = (scene_configs or {}).get(entity_id)
        item_id = unique_id
        if item_id is None and config_dict is not None:
            item_id = config_dict.get("id")
        if config_dict is not None:
            cfg_name = config_dict.get("name")
            if cfg_name:
                name = str(cfg_name)
        return str(name), (str(item_id) if item_id is not None else None), config_dict

    raw = getattr(entity, "raw_config", None)
    config_dict = dict(raw) if isinstance(raw, dict) else None
    item_id = unique_id
    if item_id is None and config_dict is not None:
        item_id = config_dict.get("id")
    return str(name), (str(item_id) if item_id is not None else None), config_dict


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


def _helper_collection_types(hass: HomeAssistant) -> frozenset[str]:
    """The storage helpers Core runs right now: the loaded built-in integrations
    whose manifest says ``helper`` and that register ``<type>/create``. A custom
    one is left out: nothing here knows which of its fields hold credentials."""
    types = set()
    for command in hass.data.get(WS_DOMAIN) or {}:
        helper_type, _, verb = command.rpartition("/")
        if verb != "create":
            continue
        try:
            integration = async_get_loaded_integration(hass, helper_type)
        except IntegrationNotLoaded:
            continue
        if integration.is_built_in and integration.integration_type == "helper":
            types.add(helper_type)
    return frozenset(types)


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
    exact: bool,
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
    ``options: None`` and ``options_withheld`` (see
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
    collection_domains = _helper_collection_types(hass)
    bodies = _helper_bodies(hass, view, collection_domains)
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
        if match_all:
            score: int | None = 100
            match_in_name = False
            match_in_config = False
        else:
            scored = _config_score(
                query_lower,
                entity_id,
                name,
                body,
                exact=exact,
                secret_values=secret_values,
            )
            if scored is None:
                continue
            score, match_in_name, match_in_config = scored
        if omit is not None and omit((entity_id, name, body)):
            continue
        results.append(
            {
                "entity_id": entity_id,
                "helper_type": domain,
                "object_id": object_id,
                "name": name,
                "kind": "collection",
                "score": score,
                "match_in_name": match_in_name,
                "match_in_config": match_in_config,
                "config": body if include_config else None,
            }
        )

    results.extend(
        _search_flow_helpers(
            hass,
            query_lower,
            match_all=match_all,
            exact=exact,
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
                "score": 100,
                "match_in_name": False,
                "match_in_config": False,
                "match_in_references": True,
            }
        )
    return results


def _search_flow_helpers(
    hass: HomeAssistant,
    query_lower: str,
    *,
    match_all: bool,
    exact: bool,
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
        if match_all:
            score = 100
            match_in_name = False
            match_in_config = False
        else:
            scored = _config_score(
                query_lower,
                title,
                title,
                options,
                exact=exact,
                secret_values=secret_values,
            )
            if scored is None:
                continue
            score, match_in_name, match_in_config = scored
        if omit is not None and omit((title, options)):
            continue
        record: dict[str, Any] = {
            "entity_id": None,
            "helper_type": domain,
            "entry_id": entry_id,
            "name": title,
            "kind": "flow",
            "score": score,
            "match_in_name": match_in_name,
            "match_in_config": match_in_config,
            # Data minimization: options only, never entry.data.
            "options": (
                _scrub_secret_values(_plainify(options), secret_values)
                if include_config and domain not in custom_domains
                else None
            ),
        }
        if domain in custom_domains:
            record["options_withheld"] = OPTIONS_WITHHELD_CUSTOM
        results.append(record)
    return results
