"""The ``ha_mcp_tools/search`` command: entity search and result assembly."""

from __future__ import annotations

from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import Any

import attr
import voluptuous as vol
from homeassistant.components.search import ItemType, Searcher
from homeassistant.const import ATTR_ENTITY_ID, ATTR_GROUP_ENTITIES
from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import llm
from homeassistant.helpers.entity import entity_sources
from homeassistant.util import dt as dt_util

from ..component_command import ComponentCommand
from ..search_locations import (
    add_location_metadata,
    add_registry_failures,
    resolve_search_location,
)
from .assist import _assist_exposure_available, _assist_should_expose
from .constants import (
    _SPLIT_RE,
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
    _area_name,
    _composed_entity_name,
    _device_dict_repr,
    _device_entry,
    _floor_name_for_area,
    _iter_states,
    _label_names,
    _reg_entity,
    _RegistryView,
    _resolve_registries,
)
from .search_bodies import EDITOR_FILES, editor_bodies
from .search_config import _search_helpers, search_config_surface
from .search_entries import entry_references
from .search_scenes import scene_configs_from_core, scene_refusal_reasons
from .search_score import _apply_hidden_penalty, _text_tier, _tokenize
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


def do_search(  # noqa: PLR0915
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    secret_values: frozenset[str] = frozenset(),
    secret_scrub_degraded: bool = False,
    saved_bodies: dict[str, dict[str, dict[str, Any]]] | None = None,
    scene_configs: Mapping[str, dict[str, Any]] | None = None,
    scene_refusals: Mapping[str, str] | None = None,
    flow_domains: frozenset[str] = FLOW_HELPER_DOMAINS,
    custom_domains: frozenset[str] = frozenset(),
    helper_flows_degraded: bool = False,
) -> dict[str, Any]:
    """Unified in-process search. Pure over ``hass`` — the WS wrapper is thin.

    Joins live registries + states, scores per the server's tiers, paginates
    per surface, and returns the ``ha_search``-shaped envelope.

    ``secret_values`` is the resolved-``!secret`` scrub set, loaded off the event
    loop by :func:`_search_prep` and passed in (default empty — the loader is
    skipped for an entity-only search, and direct callers/tests supply it
    explicitly). It keeps this function a pure, synchronous in-memory read.
    ``flow_domains`` / ``custom_domains`` name the helper flows and the custom-only
    ones among them (:func:`_flow_helper_domains`); the defaults, Core's built-in
    list and no custom domains, serve direct callers. A degraded scrub (reported by
    the pre-step for a helper search) adds :data:`SCRUB_DEGRADED_WARNING` to
    ``warnings`` when ``include_config`` is set and
    :data:`SCRUB_DEGRADED_MATCH_WARNING` when it is not; a failed read of Core's
    helper flows adds :data:`HELPER_FLOWS_DEGRADED_WARNING`. ``scene_configs``
    are the scenes' configurations the scene search matches on;
    ``scene_refusals`` the scenes whose configuration Core refused, by entity ID
    with Core's reason, which mark the result partial; with ``enforce`` a hidden
    scene is left out of them.
    """
    query_lower = (params.get("query") or "").strip().lower()
    match_all = not query_lower
    exact = params.get("exact", True)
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
    disabled_by = params.get("disabled_by")
    # Opt-in visibility filter. A non-empty dict of
    # the server's raw VisibilityConfig fields; applied as a hard entity exclude.
    visibility = params.get("visibility")

    view = _resolve_registries(hass)
    _check_registry_fields(params)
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
    partial_reasons = scene_refusal_reasons(
        {
            entity_id: reason
            for entity_id, reason in (scene_refusals or {}).items()
            if not (enforce and entity_id in hidden)
        }
    )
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
        scored_entities = search_entities(
            hass,
            view,
            query_lower,
            match_all=match_all,
            exact=exact,
            include_hidden=include_hidden,
            domain_filter=domain_filter,
            area_filter=location.area_ids if location else None,
            state_filter=state_filter,
            include_membership=membership_requested,
            include_disabled=params.get("include_disabled", False) or bool(disabled_by),
            registry_fields=registry_fields,
            disabled_by=disabled_by,
        )
        # Opt-in visibility filter: a hard exclude applied BEFORE counts/pagination,
        # exactly where the legacy path drops ``visibility_hidden`` entities at the
        # top of ``_match_exact_search_entity`` (independent of ``include_hidden``,
        # which the ``search_entities`` join already applied). See
        # :func:`_visibility_hidden_set`.
        if hidden:
            scored_entities = [
                r for r in scored_entities if r["entity_id"] not in hidden
            ]
        scored_entities.sort(
            key=lambda r: (r["_name_rank"], r["_hidden"], -r["score"], r["entity_id"])
        )
        entity_total = len(scored_entities)
        page = scored_entities[offset : offset + limit]
        _redact_hidden_members(
            page,
            hidden,
            view=view,
            include_hidden=include_hidden,
            enabled=membership_requested,
        )
        entity_has_more = offset + len(page) < entity_total
        entities = [
            _project_entity(r, include_membership=membership_requested) for r in page
        ]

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
                    view,
                    domain,
                    query_lower,
                    match_all=match_all,
                    exact=exact,
                    partial_reasons=partial_reasons,
                    diagnostics=diagnostics,
                    references=related.get(domain, set()),
                    secret_values=secret_values,
                    saved_bodies=(saved_bodies or {}).get(domain, {})
                    if include_config and domain in EDITOR_FILES
                    else None,
                    scene_configs=scene_configs,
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
                exact=exact,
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

    combined.sort(key=lambda item: (-item[1]["score"], _sort_key(item[1])))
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
    """Stable tiebreak for combined config sorting."""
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
    :func:`do_search`. For a scene search, Core's ``scene__get_config`` gives
    each configured scene's configuration, one tool call per scene, and the
    scenes it refused (:func:`scene_configs_from_core`).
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
    if SEARCH_TYPE_SCENE in search_types:
        configs, refusals = await scene_configs_from_core(hass, msg["ha_mcp_context"])
        prep["scene_configs"] = configs
        prep["scene_refusals"] = refusals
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


# --- Entity join + scoring ---------------------------------------------------
def _blank_entity_entry() -> er.RegistryEntry:
    """An entity registry entry with every value Core requires left empty: its
    record carries the field names, which do not depend on the values, so an
    empty registry knows them too."""
    values: dict[str, Any] = {
        str(field.alias): None
        for field in attr.fields(er.RegistryEntry)
        if field.init and field.default is attr.NOTHING
    }
    values.update(
        entity_id="sensor.blank",
        unique_id="blank",
        platform="blank",
        created_at=dt_util.utcnow(),
    )
    return er.RegistryEntry(**values)


def _check_registry_fields(params: Mapping[str, Any]) -> None:
    """Validate ``registry_fields`` against the fields of Core's entity registry
    record, so Core refuses one it lacks as it refuses the command's other keys.

    ``options`` is withheld: it holds a lock's or alarm panel's code in plain text.
    """
    if not params.get("registry_fields"):
        return
    fields = set(_blank_entity_entry().extended_dict)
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
    hass: HomeAssistant, view: _RegistryView, include_disabled: bool
) -> Iterator[Any]:
    states = _iter_states(hass)
    yield from states
    if include_disabled:
        live = {state.entity_id for state in states}
        for entry in _all_entity_entries(view):
            if entry.disabled_by and entry.entity_id not in live:
                yield entry


def search_entities(
    hass: HomeAssistant,
    view: _RegistryView,
    query_lower: str,
    *,
    match_all: bool,
    exact: bool,
    include_hidden: bool,
    domain_filter: str | None,
    area_filter: set[str] | None,
    state_filter: str | None,
    include_membership: bool = False,
    include_disabled: bool = False,
    registry_fields: Sequence[str] = (),
    disabled_by: str | None = None,
) -> list[dict[str, Any]]:
    """Score every state, and with ``include_disabled`` every disabled registry
    entry without a state, against the query over the joined registry view."""
    results: list[dict[str, Any]] = []
    # Lower the state filter once; the entity state is lowered per record so the
    # compare is case-insensitive (e.g. an input_select holding "Vacation"
    # matches state_filter="vacation").
    state_filter_lower = state_filter.lower() if state_filter is not None else None
    query_folded = query_lower.casefold()
    for state in _entity_candidates(hass, view, include_disabled):
        rec = _entity_record(
            state,
            view,
            include_membership=include_membership,
            registry_fields=registry_fields,
        )
        if disabled_by and rec.get("disabled_by") != disabled_by:
            continue
        if domain_filter and rec["domain"] != domain_filter:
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

        rank = None
        if match_all:
            score: int | None = _apply_hidden_penalty(100, rec["_hidden"])
            match_type = "match_all"
        else:
            rank = llm.rank_name_match(
                query_folded,
                (rec["name"], rec["friendly_name"]),
                rec["aliases"],
                (rec["entity_id"],),
            )
            tier = _text_tier(query_lower, rec["_match_texts"], fuzzy=not exact)
            if tier is None and rank is None:
                continue
            # Core's ranks 0-1 are exact name/alias matches, 2-3 partial ones.
            score = _apply_hidden_penalty(
                tier if tier is not None else (100 if rank in (0, 1) else 80),
                rec["_hidden"],
            )
            match_type = _entity_match_type(
                query_lower,
                rec["entity_id"],
                (rec["name"], rec["friendly_name"]),
                rec["domain"],
                rec["aliases"],
                exact=exact,
            )
        rec["score"] = score
        # The order: the queried entity ID first, then Core's name rank, then
        # entities Core did not rank; within one, visible before hidden, then
        # the score.
        rec["_name_rank"] = (
            -1 if rec["entity_id"] == query_lower else rank if rank is not None else 4
        )
        rec["match_type"] = match_type
        results.append(rec)
    return results


def _entity_match_type(
    query_lower: str,
    entity_id: str,
    names: tuple[str, ...],
    domain: str,
    aliases: list[str],
    *,
    exact: bool,
) -> str:
    """Classify an entity hit into the server's match_type taxonomy.

    ``names`` are the entity's composed name and its legacy ``friendly_name``;
    a hit on either is a name match.

    The component uses the server's two labelings, and counts a hit on the
    composed name, which the server cannot see, as a name match:

    - **exact mode** — the server's ``_match_exact_search_entity`` stamps a flat
      ``"exact_match"`` on every hit, so mirror that constant.
    - **fuzzy mode** — the server's ``FuzzySearchEngine`` emits a richer set that
      agents key on. ``"alias_match"`` wins when the hit is driven by an alias
      token the id/name don't already carry (the engine's ``alias_hit`` tracking
      — closes #1166); otherwise the ``_get_match_type`` tiers: ``exact_id`` /
      ``exact_name`` / ``exact_domain`` / ``partial_id`` / ``partial_name``,
      falling to ``fuzzy_match``.
    """
    if exact:
        return "exact_match"
    if _is_alias_driven(query_lower, entity_id, names, aliases):
        return "alias_match"
    return _get_match_type_tier(query_lower, entity_id, names, domain)


def _is_alias_driven(
    query_lower: str, entity_id: str, names: tuple[str, ...], aliases: list[str]
) -> bool:
    """Whether a query token lands only on an alias, mirroring the engine's alias_hit.

    Collects the alias tokens (and each alias's separator-stripped concat form)
    that are NOT already present in the id/name token set; a query token in that
    set means the names / id alone would not have surfaced this entity.
    """
    id_tail = entity_id.split(".", 1)[1] if "." in entity_id else entity_id
    id_name_tokens = set(_tokenize(entity_id))
    id_name_tokens.add(_SPLIT_RE.sub("", id_tail.lower()))
    for name in names:
        text = str(name)
        id_name_tokens.update(_tokenize(text))
        id_name_tokens.add(_SPLIT_RE.sub("", text.lower()))
    alias_only: set[str] = set()
    for alias in aliases:
        a_lower = str(alias).lower()
        for tok in _tokenize(a_lower):
            if tok not in id_name_tokens:
                alias_only.add(tok)
        a_concat = _SPLIT_RE.sub("", a_lower)
        if a_concat and a_concat not in id_name_tokens:
            alias_only.add(a_concat)
    return bool(set(_tokenize(query_lower)) & alias_only)


def _get_match_type_tier(
    query_lower: str, entity_id: str, names: tuple[str, ...], domain: str
) -> str:
    """The server's ``_get_match_type`` id/name/domain tiers (non-alias hits)."""
    eid = entity_id.lower()
    lowered = [str(name).lower() for name in names]
    if query_lower == eid:
        return "exact_id"
    if query_lower in lowered:
        return "exact_name"
    if query_lower == domain.lower():
        return "exact_domain"
    if query_lower in eid:
        return "partial_id"
    if any(query_lower in name for name in lowered):
        return "partial_name"
    return "fuzzy_match"


def _registry_enrichment(view: _RegistryView, entity_id: str) -> dict[str, Any]:
    """Join one entity_id with the entity/device/area/floor/label registries.

    The registry read behind the search record (:func:`_entity_record`). Resolves
    the entity's aliases, its area / floor NAMES and the NAMES of its own and its
    device's labels, keyed off the entity registry — no ``State`` object required, so a
    registry-only (stateless) entity is enriched too. Returns the public
    enrichment fields (``area`` / ``floor`` / ``labels`` / ``aliases``) alongside
    the internal ``_area_id`` / ``_hidden`` / ``_dev_texts`` the scorer consumes.
    """
    reg = _reg_entity(view, entity_id)
    aliases = er.async_get_entity_aliases(view.hass, reg) if reg else []
    area_id = er.async_get_effective_area_id(view.hass, reg) if reg else None
    device_id = getattr(reg, "device_id", None) if reg else None
    labels = set(getattr(reg, "labels", None) or []) if reg else set()
    hidden = bool(getattr(reg, "hidden_by", None)) if reg else False

    dev = _device_entry(view, device_id)
    dev_texts: list[str] = []
    if dev is not None:
        dev_row = _device_dict_repr(dev) or {}
        labels |= set(dev_row.get("labels") or [])
        for attr in ("name_by_user", "name", "manufacturer", "model"):
            val = dev_row.get(attr)
            if val:
                dev_texts.append(str(val))

    return {
        "area": _area_name(view, area_id),
        "floor": _floor_name_for_area(view, area_id),
        "labels": _label_names(view, labels),
        "aliases": aliases,
        "_area_id": area_id,
        "_hidden": hidden,
        "_dev_texts": dev_texts,
    }


def _entity_record(
    state: Any,
    view: _RegistryView,
    *,
    include_membership: bool = False,
    registry_fields: Sequence[str] = (),
) -> dict[str, Any]:
    """Join a state, or a disabled registry entry without one, with the
    entity/device/area/floor/label registries."""
    entity_id = getattr(state, "entity_id", "") or ""
    domain = entity_id.split(".")[0] if "." in entity_id else ""
    attrs = getattr(state, "attributes", None) or {}
    members = _normalize_member_entity_ids(attrs) if include_membership else None

    join = _registry_enrichment(view, entity_id)
    entry = _reg_entity(view, entity_id)
    composed = _composed_entity_name(view, entry)
    # A registry entry has no friendly_name attribute; it is shown by its
    # composed name. An entity outside the registry has only the legacy name.
    friendly = (
        composed or entity_id
        if isinstance(state, er.RegistryEntry)
        else attrs.get("friendly_name", entity_id)
    )
    name = composed or friendly
    area_name = join["area"]
    floor_name = join["floor"]
    label_names = join["labels"]
    aliases = join["aliases"]

    # Scored texts extend the server's id + name texts with the specific
    # joined identifiers (alias / area / floor / label / device). The bare domain
    # is deliberately excluded: matching it would score every entity of a domain
    # at the exact tier (a "light" query flooding all lights), which the server
    # does not do — domain is a filter dimension, not a scored text.
    match_texts = [
        entity_id,
        name,
        friendly,
        *aliases,
        *label_names,
        *join["_dev_texts"],
    ]
    if area_name:
        match_texts.append(area_name)
    if floor_name:
        match_texts.append(floor_name)

    return {
        "entity_id": entity_id,
        "name": name,
        "friendly_name": friendly,
        "domain": domain,
        "state": getattr(state, "state", None),
        # A State has no disabled_by; the registry entry keeps it, also while a
        # disabled entity's state is still up.
        **({"disabled_by": entry.disabled_by} if entry and entry.disabled_by else {}),
        "area": area_name,
        "floor": floor_name,
        "labels": label_names,
        "aliases": aliases,
        **(
            {
                "is_group": members is not None,
                **({"member_entity_ids": members} if members is not None else {}),
            }
            if include_membership
            else {}
        ),
        "_hidden": join["_hidden"],
        "_area_id": join["_area_id"],
        "_match_texts": match_texts,
        "_registry": _registry_values(entry, registry_fields),
    }


def _project_entity(
    rec: dict[str, Any], *, include_membership: bool = False
) -> dict[str, Any]:
    """Strip internal ``_``-prefixed keys for the wire response. Requested
    registry fields come first, so a record key of the same name wins."""
    return {
        **rec["_registry"],
        "entity_id": rec["entity_id"],
        "name": rec["name"],
        "friendly_name": rec["friendly_name"],
        "domain": rec["domain"],
        "state": rec["state"],
        **({"disabled_by": rec["disabled_by"]} if "disabled_by" in rec else {}),
        "area": rec["area"],
        "floor": rec["floor"],
        "labels": rec["labels"],
        "aliases": rec["aliases"],
        "score": rec["score"],
        "match_type": rec["match_type"],
        **(
            {"is_group": rec["is_group"]}
            if include_membership and "is_group" in rec
            else {}
        ),
        **(
            {"member_entity_ids": rec["member_entity_ids"]}
            if include_membership and "member_entity_ids" in rec
            else {}
        ),
    }


def _redact_hidden_members(
    records: list[dict[str, Any]],
    hidden: set[str],
    *,
    view: _RegistryView | None = None,
    include_hidden: bool = True,
    enabled: bool = True,
) -> None:
    """Withhold members excluded by visibility or include_hidden."""
    if not enabled:
        return
    for record in records:
        members = record.get("member_entity_ids")
        denied = bool(members and hidden.intersection(members))
        if members and not include_hidden and view is not None:
            denied = denied or any(
                getattr(_reg_entity(view, member), "hidden_by", None) is not None
                for member in members
            )
        if denied:
            record.pop("member_entity_ids", None)


def _normalize_member_entity_ids(attributes: Any) -> list[str] | None:
    """Normalize HA's modern or historical explicit group membership."""
    if not isinstance(attributes, Mapping):
        return None
    for key in (ATTR_GROUP_ENTITIES, ATTR_ENTITY_ID):
        raw = attributes.get(key)
        if isinstance(raw, (str, bytes, bytearray, Mapping)):
            continue
        if not isinstance(raw, Collection):
            continue
        members: set[str] = set()
        valid = True
        for value in raw:
            if not isinstance(value, str) or not valid_entity_id(value):
                valid = False
                break
            members.add(value)
        if valid:
            return sorted(members)
    return None


async def _search(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return do_search(hass, msg, **await _search_prep(hass, msg))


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
            vol.Optional("exact", default=True): bool,
            vol.Optional("include_hidden", default=True): bool,
            # Fields of Core's entity registry record, checked against it above.
            vol.Optional("registry_fields"): [str],
            vol.Optional("include_disabled", default=False): bool,
            # Only disabled entities with this reason; implies include_disabled.
            vol.Optional("disabled_by"): vol.In(
                [disabler.value for disabler in er.RegistryEntryDisabler]
            ),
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
