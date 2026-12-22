"""The ``ha_mcp_tools/search`` command: entity search and result assembly."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from types import MappingProxyType
from typing import Any

import voluptuous as vol
from homeassistant.components.search import ItemType, Searcher
from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources

from ..component_command import ComponentCommand
from ..search_locations import (
    add_location_metadata,
    add_registry_failures,
    resolve_search_location,
)
from .assist import _assist_exposure_available, _assist_should_expose
from .constants import (
    ALL_SEARCH_TYPES,
    CONFIG_SEARCH_TYPES,
    DEFAULT_LIMIT,
    FLOW_HELPER_DOMAINS,
    SEARCH_TYPE_AUTOMATION,
    SEARCH_TYPE_CONFIG_ENTRY,
    SEARCH_TYPE_ENTITY,
    SEARCH_TYPE_HELPER,
    SEARCH_TYPE_SCENE,
    SEARCH_TYPE_SCRIPT,
)
from .flow_domains import HELPER_FLOWS_DEGRADED_WARNING, _flow_helper_domains
from .hidden_reference import _hidden_reference_test
from .registry import (
    _all_entity_entries,
    _composed_entity_name,
    _iter_states,
    _reg_entity,
    _RegistryView,
    _resolve_registries,
)
from .search_bodies import EDITOR_FILES, configs_from_core, editor_bodies
from .search_config import _search_helpers, search_config_surface
from .search_entries import entry_references
from .search_filters import SCHEMA as ENTITY_FILTER_SCHEMA
from .search_filters import entity_filters, entity_test, wants_disabled
from .search_sources import find_entities, group_members
from .secrets import (
    SCRUB_DEGRADED_MATCH_WARNING,
    SCRUB_DEGRADED_WARNING,
    _load_secret_scrub,
    _load_secret_values,
)
from .visibility import (
    _visibility_hidden_set,
    _visibility_inventory,
    _visibility_warnings,
)


async def do_search(  # noqa: PLR0915
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    secret_values: frozenset[str] = frozenset(),
    secret_scrub_degraded: bool = False,
    saved_bodies: dict[str, dict[str, dict[str, Any]]] | None = None,
    configs: Mapping[str, dict[str, dict[str, Any]]] | None = None,
    flow_domains: frozenset[str] = FLOW_HELPER_DOMAINS,
    custom_domains: frozenset[str] = frozenset(),
    helper_flows_degraded: bool = False,
) -> dict[str, Any]:
    """Unified in-process search over ``hass``; the WS wrapper is thin.

    Joins live registries + states, asks Home Assistant's own searches what the
    query finds, paginates per surface, and returns the ``ha_search``-shaped
    envelope.

    ``secret_values`` is the resolved-``!secret`` scrub set, loaded off the event
    loop by :func:`_search_prep` and passed in (default empty — the loader is
    skipped for an entity-only search, and direct callers/tests supply it
    explicitly).
    ``flow_domains`` / ``custom_domains`` name the helper flows and the custom-only
    ones among them (:func:`_flow_helper_domains`); the defaults, Core's built-in
    list and no custom domains, serve direct callers. A degraded scrub (reported by
    the pre-step for a helper search) adds :data:`SCRUB_DEGRADED_WARNING` to
    ``warnings`` when ``include_config`` is set and
    :data:`SCRUB_DEGRADED_MATCH_WARNING` when it is not; a failed read of Core's
    helper flows adds :data:`HELPER_FLOWS_DEGRADED_WARNING`. ``configs``
    holds, by domain, the configurations the text search matches on.
    """
    query_lower = (params.get("query") or "").strip().lower()
    match_all = not query_lower
    include_hidden = params.get("include_hidden", True)
    include_config = params.get("include_config", False)
    limit = params.get("limit", DEFAULT_LIMIT)
    offset = params.get("offset", 0)
    search_types = params.get("search_types") or ALL_SEARCH_TYPES
    domain_filter = params.get("domain_filter")
    area_filter = params.get("area_filter")
    state_filter = params.get("state_filter")
    membership_requested = bool(params.get("result_fields"))
    registry_fields = params.get("registry_fields") or ()
    filters = entity_filters(params)
    include_disabled = params.get("include_disabled", False) or wants_disabled(filters)
    # Opt-in visibility filter. A non-empty dict of
    # the server's raw VisibilityConfig fields; applied as a hard entity exclude.
    visibility = params.get("visibility")

    view = _resolve_registries(hass)
    _check_registry_fields(view, params)
    diagnostics: dict[str, int] = {}
    # Visibility degradation warnings (unknown category /
    # empty-registry allowlist / Assist unavailable), collected in the entity block
    # below when a visibility filter is applied. Surfaced additively so the fast
    # path isn't silent about incomplete filtering (parity with the server's
    # hidden_entity_ids warnings).
    visibility_warnings: list[str] = []
    hidden: set[str] = set()
    # The wire's ``enforce``: also omit the config
    # records that reference a hidden entity, before counts/pagination.
    enforce = isinstance(visibility, Mapping) and bool(visibility.get("enforce"))
    if (
        isinstance(visibility, Mapping)
        and visibility
        and (enforce or SEARCH_TYPE_ENTITY in search_types)
    ):
        hidden, known, visibility_warnings, _ = _search_hidden(hass, view, visibility)
    omit = (
        _hidden_reference_test(view, _iter_states(hass), hidden, known)
        if enforce and hidden
        else None
    )
    partial_reasons: list[str] = []
    location = (
        resolve_search_location(view, area_filter)
        if area_filter and SEARCH_TYPE_ENTITY in search_types
        else None
    )

    # ``secret_values`` (loaded off-loop by _search_prep) scrubs resolved-!secret
    # plaintext from the config-body match corpus and from emitted flow-helper
    # options: a YAML-loaded automation/script/scene body (or a flow-helper's
    # options) can carry a secret resolved to plaintext, and matching inside it
    # would make ha_search a probe oracle (query a suspected secret, confirm via
    # match_in_config). See _load_secret_scrub.

    # --- Entities ------------------------------------------------------------
    entities: list[dict[str, Any]] = []
    entity_total = 0
    entity_has_more = False
    if SEARCH_TYPE_ENTITY in search_types:
        found = search_entities(
            hass,
            view,
            include_hidden=include_hidden,
            domain_filter=domain_filter,
            area_filter=location.area_ids if location else None,
            state_filter=state_filter,
            include_disabled=include_disabled,
            registry_fields=registry_fields,
            filters=filters,
        )
        # Opt-in visibility filter: a hard exclude applied BEFORE counts/pagination,
        # independent of ``include_hidden``. See :func:`_visibility_hidden_set`.
        records = {r["entity_id"]: r for r in found if r["entity_id"] not in hidden}
        order, reasons = await find_entities(
            hass, view, query_lower, sorted(records), include_disabled
        )
        partial_reasons.extend(reasons)
        matches = [records[entity_id] for entity_id in order]
        entity_total = len(matches)
        page = matches[offset : offset + limit]
        entity_has_more = offset + len(page) < entity_total
        entities = [_project_entity(r) for r in page]
        if membership_requested:
            partial_reasons.extend(
                await _add_membership(hass, view, entities, hidden, include_hidden)
            )

    # --- Config surfaces (automations, scripts, scenes, helpers, entries) ----
    # One combined pagination window, mirroring the server's config branch.
    combined: list[tuple[str, dict[str, Any]]] = []
    # What Core's Related dialog lists for the entity. Skipped for a query that
    # is a secret or names a hidden entity, which the text scan withholds too.
    related = (
        Searcher(hass, entity_sources(hass)).async_search(ItemType.ENTITY, query_lower)
        if valid_entity_id(query_lower)
        and query_lower not in secret_values
        and any(t in search_types for t in (*CONFIG_SEARCH_TYPES, SEARCH_TYPE_HELPER))
        and not (omit and omit(query_lower))
        else {}
    )
    for domain in CONFIG_SEARCH_TYPES:
        if domain in search_types:
            combined.extend(
                (domain, rec)
                for rec in search_config_surface(
                    hass,
                    domain,
                    query_lower,
                    match_all=match_all,
                    partial_reasons=partial_reasons,
                    diagnostics=diagnostics,
                    references=related.get(domain, set()),
                    secret_values=secret_values,
                    include_config=include_config,
                    saved_bodies=(saved_bodies or {}).get(domain, {})
                    if include_config and domain in EDITOR_FILES
                    else None,
                    configs=(configs or {}).get(domain, {}),
                    omit=omit,
                )
            )
    if SEARCH_TYPE_HELPER in search_types:
        combined.extend(
            ("helper", rec)
            for rec in _search_helpers(
                hass,
                view,
                query_lower,
                match_all=match_all,
                include_config=include_config,
                references=related.get(ItemType.GROUP, set())
                | related.get(ItemType.PERSON, set()),
                secret_values=secret_values,
                flow_domains=flow_domains,
                custom_domains=custom_domains,
                omit=omit,
            )
        )
    entry_reference_search = SEARCH_TYPE_CONFIG_ENTRY in search_types and (
        valid_entity_id(query_lower) or params.get("search_types") is not None
    )
    if entry_reference_search and secret_scrub_degraded:
        partial_reasons.append(
            "Integration settings were skipped because the secret scrub was unavailable."
        )
    elif entry_reference_search:
        listed = {
            rec.get("entry_id") for surface, rec in combined if surface == "helper"
        }
        combined.extend(
            (SEARCH_TYPE_CONFIG_ENTRY, record)
            for record in entry_references(
                hass, query_lower, secret_values, omit, partial_reasons
            )
            if record["entry_id"] not in listed
        )
    # After every phase: the helper phase reads the entity registry too.
    add_registry_failures(location, view._access_failures, diagnostics, partial_reasons)

    combined.sort(key=lambda item: _sort_key(item[1]))
    config_total = len(combined)
    config_page = combined[offset : offset + limit]
    config_has_more = offset + len(config_page) < config_total

    buckets: dict[str, list[dict[str, Any]]] = {
        "automations": [],
        "scripts": [],
        "scenes": [],
        "helpers": [],
        "config_entries": [],
    }
    bucket_of = {
        SEARCH_TYPE_AUTOMATION: "automations",
        SEARCH_TYPE_SCRIPT: "scripts",
        SEARCH_TYPE_SCENE: "scenes",
        "helper": "helpers",
        SEARCH_TYPE_CONFIG_ENTRY: "config_entries",
    }
    for surface, rec in config_page:
        buckets[bucket_of[surface]].append(rec)

    result: dict[str, Any] = {
        "entities": entities,
        "entity_total_matches": entity_total,
        "entity_has_more": entity_has_more,
        **buckets,
        "entry_reference_search": entry_reference_search,
        "config_total_matches": config_total,
        "config_has_more": config_has_more,
        "partial": bool(partial_reasons),
        "partial_reason": " ; ".join(partial_reasons) if partial_reasons else None,
    }
    _add_optional_keys(
        result,
        diagnostics,
        visibility_warnings,
        _degradation_warnings(
            scrub_degraded=secret_scrub_degraded,
            include_config=include_config,
            flows_degraded=helper_flows_degraded,
        ),
    )
    return add_location_metadata(result, location)


def _search_hidden(
    hass: HomeAssistant, view: _RegistryView, visibility: Mapping[str, Any]
) -> tuple[set[str], set[str], list[str], bool]:
    """The entity_ids the ``visibility`` wire hides, every entity_id Home
    Assistant knows, the wire's warnings, and whether a dimension it asks for
    could not be applied."""
    states_list = _iter_states(hass)
    inventory = _visibility_inventory(view, states_list, visibility)
    assist_applies = (
        bool(visibility.get("respect_assist_exposure"))
        and not inventory.allowlist.authorized
    )
    # Short-circuit the probe unless Assist applies. True on the skipped path
    # means there is no Assist degradation to report; the hidden-set helper does
    # not consult Assist while an authorizing allowlist is active (a legacy wire
    # keeps Assist in play, so the probe still runs).
    assist_available = not assist_applies or _assist_exposure_available(hass)
    hidden = _visibility_hidden_set(
        view,
        states_list,
        visibility,
        lambda eid: _assist_should_expose(hass, eid),
        assist_available=assist_available,
        inventory=inventory,
    )
    warnings = _visibility_warnings(
        view,
        states_list,
        visibility,
        assist_available=assist_available,
        inventory=inventory,
    )
    return (
        hidden,
        inventory.state_ids | set(inventory.registry_by_id),
        warnings,
        inventory.allowlist.degraded or not assist_available,
    )


def do_hidden_entities(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """The entities the ``visibility`` wire hides, for the server's own filter.

    ``{entity_ids: [...], warnings: [...], degraded: bool}``; ``degraded`` says a
    dimension the wire asks for could not be applied, which the warnings name.
    """
    hidden, _known, warnings, degraded = _search_hidden(
        hass, _resolve_registries(hass), params["visibility"]
    )
    return {"entity_ids": sorted(hidden), "warnings": warnings, "degraded": degraded}


def _degradation_warnings(
    *, scrub_degraded: bool, include_config: bool, flows_degraded: bool
) -> list[str]:
    """The warnings for a pre-step that ran degraded (helper searches only)."""
    out: list[str] = []
    if scrub_degraded:
        out.append(
            SCRUB_DEGRADED_WARNING if include_config else SCRUB_DEGRADED_MATCH_WARNING
        )
    if flows_degraded:
        out.append(HELPER_FLOWS_DEGRADED_WARNING)
    return out


def _add_optional_keys(
    result: dict[str, Any],
    diagnostics: dict[str, int],
    visibility_warnings: list[str],
    degradation_warnings: list[str],
) -> None:
    """Set the keys a search response carries only when they have content."""
    if diagnostics:
        result["diagnostics"] = diagnostics
    if degradation_warnings:
        result.setdefault("warnings", []).extend(degradation_warnings)
    # Additive (present only when non-empty, no schema_version bump): the server's
    # ha_search consumer merges these into the response's top-level warnings.
    if visibility_warnings:
        result["visibility_warnings"] = visibility_warnings


def _sort_key(rec: dict[str, Any]) -> str:
    """The order of the combined config results."""
    return str(
        rec.get("entity_id")
        or rec.get("id")
        or rec.get("name")
        or rec.get("entry_id")
        or ""
    )


async def _search_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Async pre-step for ``search``: load the secret-scrub set off the loop, and
    for a helper search ask Core which domains are helper flows
    (:func:`_flow_helper_domains`).

    The scrub only applies to config, helper and config-entry surfaces, so an
    entity-only search skips the ``secrets.yaml`` read entirely (perf gate). When
    a scrubbed surface is requested, the blocking ``open()`` + ``yaml.safe_load``
    runs in the executor via :meth:`hass.async_add_executor_job` so the WS
    handler never blocks the event loop. The loaded set, for a helper or
    config-entry search the degraded flag (which skips the entry search), and
    for a helper search the :func:`_flow_helper_domains` keys, are handed to
    :func:`do_search`. A search of them reads each automation's, script's and
    scene's configuration from Core's tool (:func:`configs_from_core`).
    """
    search_types = msg.get("search_types") or ALL_SEARCH_TYPES
    scrub_surfaces = (
        *CONFIG_SEARCH_TYPES,
        SEARCH_TYPE_HELPER,
        SEARCH_TYPE_CONFIG_ENTRY,
    )
    if not any(st in search_types for st in scrub_surfaces):
        return {"secret_values": frozenset()}
    prep: dict[str, Any] = {}
    prep["configs"] = {
        domain: await configs_from_core(hass, msg["ha_mcp_context"], domain)
        for domain in CONFIG_SEARCH_TYPES
        if domain in search_types
    }
    domains = [domain for domain in EDITOR_FILES if domain in search_types]
    if msg.get("include_config") and domains:
        prep["saved_bodies"] = await hass.async_add_executor_job(
            editor_bodies, hass, domains
        )
    if SEARCH_TYPE_HELPER not in search_types:
        if SEARCH_TYPE_CONFIG_ENTRY in search_types:
            values, degraded = await hass.async_add_executor_job(
                _load_secret_scrub, hass
            )
            return {**prep, "secret_values": values, "secret_scrub_degraded": degraded}
        values = await hass.async_add_executor_job(_load_secret_values, hass)
        return {**prep, "secret_values": values}
    values, degraded = await hass.async_add_executor_job(_load_secret_scrub, hass)
    return {
        "secret_values": values,
        "secret_scrub_degraded": degraded,
        **prep,
        **await _flow_helper_domains(hass),
    }


# --- Entity join --------------------------------------------------------------
def _check_registry_fields(view: _RegistryView, params: Mapping[str, Any]) -> None:
    """Validate ``registry_fields`` against the record of an entry Core's entity
    registry holds, so Core refuses one it lacks as it refuses the command's
    other keys. An empty registry has no record to read a field from.

    ``options`` is withheld: it holds a lock's or alarm panel's code in plain text.
    """
    if not params.get("registry_fields") or not (entries := _all_entity_entries(view)):
        return
    fields = set(entries[0].extended_dict)
    fields.discard("options")
    vol.Schema(
        {vol.Optional("registry_fields"): [vol.In(sorted(fields))]},
        extra=vol.ALLOW_EXTRA,
    )(dict(params))


def _registry_values(
    entry: er.RegistryEntry | None, names: Sequence[str]
) -> dict[str, Any]:
    """The named fields of the entity's registry record, none without one."""
    if not names or entry is None:
        return {}
    record = entry.extended_dict
    return {name: record[name] for name in names}


def _entity_candidates(
    hass: HomeAssistant,
    view: _RegistryView,
    include_disabled: bool,
    domain: str | None,
) -> Iterator[Any]:
    states = hass.states.async_all(domain)
    yield from states
    if include_disabled:
        live = {state.entity_id for state in states}
        for entry in _all_entity_entries(view):
            if (
                entry.disabled_by
                and entry.entity_id not in live
                and domain in (None, entry.domain)
            ):
                yield entry


def search_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    *,
    include_hidden: bool,
    domain_filter: str | None,
    area_filter: set[str] | None,
    state_filter: str | None,
    include_disabled: bool = False,
    registry_fields: Sequence[str] = (),
    filters: Mapping[str, str] = MappingProxyType({}),
) -> list[dict[str, Any]]:
    """The record of every state, and with ``include_disabled`` of every disabled
    registry entry without a state, that passes the filters."""
    results: list[dict[str, Any]] = []
    # Lower the state filter once; the entity state is lowered per record so the
    # compare is case-insensitive (e.g. an input_select holding "Vacation"
    # matches state_filter="vacation").
    state_filter_lower = state_filter.lower() if state_filter is not None else None
    passes = entity_test(hass, filters)
    for state in _entity_candidates(
        hass, view, include_disabled, domain_filter or None
    ):
        rec = _entity_record(
            state,
            view,
            registry_fields=registry_fields,
        )
        entity_id = rec["entity_id"]
        if not passes(entity_id, _reg_entity(view, entity_id)):
            continue
        if rec["_hidden"] and not include_hidden:
            continue
        if (
            state_filter_lower is not None
            and (rec["state"] or "").lower() != state_filter_lower
        ):
            continue
        if area_filter is not None and rec["_area_id"] not in area_filter:
            continue
        results.append(rec)
    return results


def _entity_record(
    state: Any,
    view: _RegistryView,
    *,
    registry_fields: Sequence[str] = (),
) -> dict[str, Any]:
    """A state, or a disabled registry entry without one, with its registry
    entry's fields and the internal ``_area_id`` / ``_hidden`` the filters read."""
    entity_id = getattr(state, "entity_id", "") or ""
    attrs = getattr(state, "attributes", None) or {}
    entry = _reg_entity(view, entity_id)
    composed = _composed_entity_name(view, entry)
    # A registry entry has no friendly_name attribute; it is shown by its
    # composed name. An entity outside the registry has only the legacy name.
    friendly = (
        composed or entity_id
        if isinstance(state, er.RegistryEntry)
        else attrs.get("friendly_name", entity_id)
    )
    return {
        "entity_id": entity_id,
        "name": composed or friendly,
        "friendly_name": friendly,
        "domain": state.domain,
        "state": getattr(state, "state", None),
        # A State has no disabled_by; the registry entry keeps it, also while a
        # disabled entity's state is still up.
        **({"disabled_by": entry.disabled_by} if entry and entry.disabled_by else {}),
        "_hidden": bool(entry and entry.hidden_by),
        "_area_id": er.async_get_effective_area_id(view.hass, entry) if entry else None,
        "_registry": _registry_values(entry, registry_fields),
    }


def _project_entity(rec: dict[str, Any]) -> dict[str, Any]:
    """Strip internal ``_``-prefixed keys for the wire response. Requested
    registry fields come first, so a record key of the same name wins."""
    return {
        **rec["_registry"],
        **{key: value for key, value in rec.items() if not key.startswith("_")},
    }


async def _add_membership(
    hass: HomeAssistant,
    view: _RegistryView,
    records: list[dict[str, Any]],
    hidden: set[str],
    include_hidden: bool,
) -> list[str]:
    """Add ``is_group`` and ``member_entity_ids``, or return why they are
    missing. The members are withheld when visibility or ``include_hidden``
    leaves one of them out."""
    try:
        members = await group_members(hass, view, [r["entity_id"] for r in records])
    except (HomeAssistantError, TimeoutError, ValueError) as err:
        return [f"Group members were not determined: {str(err) or 'it took too long'}"]
    for record in records:
        ids = members[record["entity_id"]]
        record["is_group"] = ids is not None
        if ids is None or hidden.intersection(ids):
            continue
        if not include_hidden and any(
            getattr(_reg_entity(view, member), "hidden_by", None) for member in ids
        ):
            continue
        record["member_entity_ids"] = ids
    return []


async def _search(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return await do_search(hass, msg, **await _search_prep(hass, msg))


async def _hidden_entities(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return do_hidden_entities(hass, msg)


# test_component_search_visibility_contract.py pins these keys to the server's visibility wire format.
_VISIBILITY_LIST_KEYS = (
    "exclude_categories",
    "deny_entity_ids",
    "exclude_areas",
    "exclude_labels",
    "allow_entity_ids",
    "allow_areas",
    "allow_labels",
)
_VISIBILITY_BOOL_KEYS = (
    "exclude_hidden",
    "respect_assist_exposure",
    "enforce",
)


def _visibility_param_schema() -> Any:
    """Schema of ``visibility`` in ``search`` and ``hidden_entities``: exactly these keys.

    The nine hide dimensions plus the ``enforce`` flag (with it the config
    records referencing a hidden entity are omitted).
    Enumerating the known keys (PREVENT_EXTRA is
    voluptuous' default for a nested ``Schema``) makes an unknown key a loud
    ``invalid_format`` command error rather than a silent drop, so a newer server
    never gets a partly filtered answer.
    """
    schema: dict[Any, Any] = {vol.Optional(key): [str] for key in _VISIBILITY_LIST_KEYS}
    schema.update({vol.Optional(key): bool for key in _VISIBILITY_BOOL_KEYS})
    return vol.Schema(schema)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="search",
        schema={
            vol.Optional("query"): vol.Any(str, None),
            vol.Optional("search_types"): [vol.In(ALL_SEARCH_TYPES)],
            vol.Optional("domain_filter"): str,
            vol.Optional("area_filter"): str,
            vol.Optional("state_filter"): str,
            vol.Optional("result_fields"): [vol.In(("is_group", "member_entity_ids"))],
            vol.Optional("include_hidden", default=True): bool,
            # Fields of Core's entity registry record, checked against it above.
            vol.Optional("registry_fields"): [str],
            vol.Optional("include_disabled", default=False): bool,
            **ENTITY_FILTER_SCHEMA,
            vol.Optional("include_config", default=False): bool,
            vol.Optional("limit", default=DEFAULT_LIMIT): vol.All(
                int, vol.Range(min=1)
            ),
            vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
            vol.Optional("visibility"): _visibility_param_schema(),
        },
        handler=_search,
    ),
    ComponentCommand(
        name="hidden_entities",
        schema={
            vol.Required("visibility"): _visibility_param_schema(),
        },
        handler=_hidden_entities,
    ),
)
