"""Pure resolver: compute the hidden entity_id set from a registry list + config.

The filter has an explicit precedence ladder. Concrete deny IDs and area/label
exclusions always win. When an allowlist is active, a matching entity is
authorized past the broad automatic category, Home Assistant hidden-state, and
Assist-exposure filters; nonmatching entities are hidden. Without an allowlist,
all configured filters apply normally.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .._vendor.fastmcp.exceptions import ToolError
from ..tools.component_advice import (
    component_unusable_warning,
    raise_component_unusable,
)
from ..tools.component_api import ask_component
from ..tools.component_devices import device_areas, device_list_reply, entity_area
from ..tools.no_component import no_component_only
from ..utils.data_paths import get_data_dir
from .model import VisibilityConfig, VisibilityWire
from .persistence import load_visibility_config

logger = logging.getLogger(__name__)

_REGISTRY_UNAVAILABLE_WARNING = (
    "Entity visibility filter is enabled but the entity registry was "
    "unavailable; registry-derived filters are skipped (the denylist and "
    "explicit allow_entity_ids still apply)."
)
# Home Assistant's Assist exposure is read through the component.
_ASSIST_NEEDS_COMPONENT_WARNING = component_unusable_warning(
    None,
    "the entity visibility filter skips respect_assist_exposure for this "
    "request (other dimensions still apply)",
)
_ALLOWLIST_REGISTRY_EMPTY_WARNING = (
    "Entity visibility filter is enabled with an area/label allowlist but the "
    "entity registry returned no entries; those allow dimensions are skipped for "
    "this request (an allow_entity_ids list, if set, still applies) so the filter "
    "does not blank every entity."
)


class VisibilityDataUnavailable(Exception):
    """Raised in strict resolver mode when a hide dimension would degrade open.

    The default (search) resolver path is fail-OPEN: a degraded registry drops the
    registry-derived dimensions and returns a warning so a config problem never
    blanks the instance from the agent. Enforcement mode (issue #2015) cannot
    tolerate that — a silently dropped area/label deny would leak the very entities
    it must conceal — so it calls the resolver with ``strict=True``, turning every
    degradation that would otherwise surface a degraded-dimension warning
    (``_REGISTRY_UNAVAILABLE_WARNING``, ``_ALLOWLIST_REGISTRY_EMPTY_WARNING``, an
    unusable device registry, or a config-load failure) into this exception
    (fail closed). ``respect_assist_exposure`` without the component raises the
    component's own error instead, which says to install it.
    """


def _normalize_labels(raw: object) -> list[str]:
    """Coerce a registry entry's ``labels`` field to a list for set ops.

    A bare string counts as one label (not char-iterated); an unexpected
    non-iterable payload skips label matching for that entry rather than raising
    and fail-open-disabling the whole filter.
    """
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, (list, tuple, set)):
        return list(raw)
    return []


def _parse_device_registry(
    device_registry_result: object,
) -> tuple[dict[str, str | None], dict[str, list[str]]]:
    """Parse ``device_list_reply`` into device_id -> effective area / labels.

    Tolerates a missing/degraded payload (returns empty maps) so the area/label
    dimensions simply fall back to entity-level matching instead of failing.
    """
    rows = (
        device_registry_result.get("result")
        if isinstance(device_registry_result, dict)
        else None
    )
    if not isinstance(rows, list):
        return {}, {}
    devices = [row for row in rows if isinstance(row, dict) and row.get("id")]
    return device_areas(devices), {
        row["id"]: _normalize_labels(row.get("labels")) for row in devices
    }


def _effective_labels(
    entry: dict[str, Any], device_labels: dict[str, list[str]]
) -> list[str]:
    """Entity labels plus its device's labels (device labels apply to entities)."""
    result = _normalize_labels(entry.get("labels"))
    device_id = entry.get("device_id")
    if isinstance(device_id, str) and device_id in device_labels:
        result = result + device_labels[device_id]
    return result


def _index_registry_by_id(entries: list[Any]) -> dict[str, dict[str, Any]]:
    """Index registry entries by entity_id, skipping malformed rows."""
    registry_by_id: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("entity_id"):
            registry_by_id[entry["entity_id"]] = entry
    return registry_by_id


def _index_state_device_class(states_result: object | None) -> dict[str, str | None]:
    """Index the live states list as entity_id -> effective device_class."""
    state_device_class: dict[str, str | None] = {}
    if isinstance(states_result, list):
        for state in states_result:
            if isinstance(state, dict) and state.get("entity_id"):
                attrs = state.get("attributes")
                dc = attrs.get("device_class") if isinstance(attrs, dict) else None
                state_device_class[state["entity_id"]] = dc
    return state_device_class


def _excluded_by_dimensions(
    registry_by_id: dict[str, dict[str, Any]],
    denied: set[str],
    categories: set[str],
    config: VisibilityConfig,
    areas: set[str],
    labels: set[str],
    device_area: dict[str, str | None],
    device_labels: dict[str, list[str]],
    *,
    automatic_excludes_active: bool,
) -> set[str]:
    """Return registry entities hidden by automatic or hard excludes.

    Category and HA-hidden filters are broad automatic exclusions and are skipped
    for an active allowlist. Concrete area/label exclusions remain hard conflicts
    and always win. All are registry-derived, so states-only entities cannot match.
    """
    excluded: set[str] = set()
    for eid, entry in registry_by_id.items():
        if eid in denied:
            continue  # already hidden via the seed
        if automatic_excludes_active:
            if categories and entry.get("entity_category") in categories:
                excluded.add(eid)
                continue
            if config.exclude_hidden and entry.get("hidden_by") is not None:
                excluded.add(eid)
                continue
        if areas and entity_area(entry, device_area) in areas:
            excluded.add(eid)
            continue
        if labels and labels.intersection(_effective_labels(entry, device_labels)):
            excluded.add(eid)
    return excluded


def _not_allowed(
    candidate_ids: set[str],
    hidden: set[str],
    registry_by_id: dict[str, dict[str, Any]],
    allow_entity_ids: set[str],
    allow_areas: set[str],
    allow_labels: set[str],
    device_area: dict[str, str | None],
    device_labels: dict[str, list[str]],
) -> set[str]:
    """Return the candidates an active allowlist hides: those matching none of
    its dimensions."""
    newly_hidden: set[str] = set()
    for eid in candidate_ids:
        if eid in hidden:
            continue
        entry = registry_by_id.get(eid)
        if not (
            eid in allow_entity_ids
            or (entry is not None and entity_area(entry, device_area) in allow_areas)
            or (
                entry is not None
                and allow_labels.intersection(_effective_labels(entry, device_labels))
            )
        ):
            newly_hidden.add(eid)
    return newly_hidden


def _usable_registry_entries(
    registry_result: object, strict: bool, warnings: list[str]
) -> list[Any] | None:
    """Return the registry entries list, or None to degrade to registry-independent
    dimensions only.

    A degraded registry (not a success dict, or a non-list ``result``) fails OPEN
    for search callers — logs, appends ``_REGISTRY_UNAVAILABLE_WARNING``, and
    returns None so the caller honors just the denylist and an explicit
    ``allow_entity_ids`` list. Under ``strict`` it raises
    :class:`VisibilityDataUnavailable` instead (enforcement fails closed).
    """
    if not isinstance(registry_result, dict) or not registry_result.get("success"):
        if strict:
            raise VisibilityDataUnavailable(_REGISTRY_UNAVAILABLE_WARNING)
        logger.warning(
            "entity visibility filter enabled but the registry payload was "
            "unusable; only registry-independent dimensions apply for this request"
        )
        warnings.append(_REGISTRY_UNAVAILABLE_WARNING)
        return None
    entries = registry_result.get("result", [])
    if not isinstance(entries, list):
        if strict:
            raise VisibilityDataUnavailable(_REGISTRY_UNAVAILABLE_WARNING)
        logger.warning(
            "entity visibility filter enabled but the registry 'result' was not "
            "a list; only registry-independent dimensions apply for this request"
        )
        warnings.append(_REGISTRY_UNAVAILABLE_WARNING)
        return None
    return entries


def hidden_entity_ids(
    registry_result: object,
    config: VisibilityConfig,
    states_result: object | None = None,
    device_registry_result: object | None = None,
    *,
    strict: bool = False,
) -> tuple[set[str], list[str]]:
    """Return ``(hidden_entity_ids, warnings)``.

    ``strict`` (default False; the enforcement middleware and the bulk selector set
    it) flips every fail-open degradation that would produce a degraded-dimension
    warning into a :class:`VisibilityDataUnavailable` raise instead, so a degraded
    registry never silently leaks the entities an enforced area/label/allow deny should conceal.

    ``hidden`` is empty when disabled. When the registry payload is unusable the
    registry-derived dimensions fail open (never hide on bad input); the denylist
    and an explicit ``allow_entity_ids`` list need no registry data and are
    honored regardless. ``warnings`` carries operator-facing
    notes (degraded registry, an empty-registry allowlist degradation, an Assist
    dimension that needs the component) for the caller to surface at the
    response level.

    ``states_result`` (the live states list the seam already holds) widens the
    allowlist to states-only entities (YAML/template entities absent from the
    registry). Without it the allowlist matches registry entities only.

    ``device_registry_result`` (``device_list_reply``) supplies the device
    area/labels an entity inherits: HA resolves an entity's effective area as its
    own ``area_id`` falling back to its device's effective area, and a device's
    labels apply to its entities. The area/label exclude and allow dimensions match on
    that effective area/labels, so a device-bound entity (registry ``area_id``
    None + a ``device_id``) is filtered by its device's area/labels. Without the
    payload those dimensions fall back to entity-level matching only, which misses
    device-bound entities (most real ones).

    This is a pure function. Assist exposure is Home Assistant's own, read
    through the component; this route skips that dimension with a warning.
    Hard ID/area/label exclusions win, then an allow match authorizes past the
    broad category and hidden filters.
    """
    if not config.enabled:
        return set(), []

    warnings: list[str] = []
    # A category no registry entry carries hides nothing.
    categories = set(config.exclude_categories)

    denied = set(config.deny_entity_ids)
    allow_entity_ids = set(config.allow_entity_ids)

    # Enabled past this point, so an unusable registry is a real degradation the
    # operator should see as a warning. The registry-independent dimensions still
    # apply: the denylist, and an explicit allow_entity_ids list restricting the
    # states-only universe. Only the registry-derived dimensions degrade to open
    # (or, in strict mode, _usable_registry_entries raises instead of degrading).
    entries = _usable_registry_entries(registry_result, strict, warnings)
    if entries is None:
        hidden_without_registry = set(denied)
        if allow_entity_ids:
            hidden_without_registry |= {
                eid
                for eid in _index_state_device_class(states_result)
                if eid not in allow_entity_ids
            }
        return hidden_without_registry, warnings

    # Index the registry by entity_id and the live states, the states-only
    # entity universe (an allowlist must be
    # able to hide YAML/template entities that have no registry entry).
    registry_by_id = _index_registry_by_id(entries)
    state_device_class = _index_state_device_class(states_result)

    # Device-inherited area/labels: HA resolves an entity's effective area as its
    # own area_id else its device's, and device labels apply to its entities. A
    # missing/degraded device payload leaves both maps empty, so the area/label
    # dimensions fall back to entity-level matching.
    areas = set(config.exclude_areas)
    labels = set(config.exclude_labels)
    allow_areas = set(config.allow_areas)
    allow_labels = set(config.allow_labels)
    device_area, device_labels = _parse_device_registry(device_registry_result)
    # An allowlist is active only when at least one allow_* dimension is set. When
    # active it inverts the default: an entity is hidden unless it matches one of
    # the allow dimensions, and a match authorizes it past the broad
    # category/HA-hidden/Assist filters (never past deny or area/label excludes).
    # Empty allow_* => inactive => nothing hidden by allow.
    allow_active = bool(allow_areas or allow_labels or allow_entity_ids)

    # Fail-open guard: an area/label allowlist needs registry data to match. If
    # the registry came back empty (success but no usable entries) those
    # dimensions can match nothing, so restrict mode would hide every candidate -
    # the fail-closed blank the design forbids. Drop the registry-derived allow
    # dimensions and warn; a registry-independent allow_entity_ids list still
    # applies. Only fires when there are states-only candidates to protect.
    if _registry_allowlist_degrades(
        allow_areas, allow_labels, registry_by_id, state_device_class
    ):
        if strict:
            raise VisibilityDataUnavailable(_ALLOWLIST_REGISTRY_EMPTY_WARNING)
        warnings.append(_ALLOWLIST_REGISTRY_EMPTY_WARNING)
        allow_areas = set()
        allow_labels = set()
        allow_active = bool(allow_entity_ids)

    # Seed with the explicit denylist: deny is a literal entity_id match and must
    # hide an entity even when it has no entity-registry entry (legacy YAML /
    # template entities live only in states, not the registry). Because deny needs
    # no registry data, the degraded early returns above still honor it
    # (fail-fully-open was not the goal); only the registry-derived dimensions
    # degrade to open on a bad read.
    hidden: set[str] = set(denied)
    hidden |= _excluded_by_dimensions(
        registry_by_id,
        denied,
        categories,
        config,
        areas,
        labels,
        device_area,
        device_labels,
        automatic_excludes_active=not allow_active,
    )

    # An allowlist reaches states-only entities and authorizes past Assist.
    if allow_active:
        hidden |= _not_allowed(
            set(registry_by_id) | set(state_device_class),
            hidden,
            registry_by_id,
            allow_entity_ids,
            allow_areas,
            allow_labels,
            device_area,
            device_labels,
        )
    elif config.respect_assist_exposure:
        # Under strict mode a skipped dimension could leak an un-exposed
        # entity, so the call fails with what to do about it.
        if strict:
            raise_component_unusable(
                None, "enforce mode cannot apply respect_assist_exposure"
            )
        warnings.append(_ASSIST_NEEDS_COMPONENT_WARNING)

    return hidden, warnings


def _registry_allowlist_degrades(
    allow_areas: set[str],
    allow_labels: set[str],
    registry_by_id: dict[str, Any],
    state_device_class: dict[str, str | None],
) -> bool:
    """The empty-registry fail-open guard: area/label allow dimensions cannot match.

    ``hidden_entity_ids`` then drops those dimensions.
    """
    return bool(
        (allow_areas or allow_labels) and not registry_by_id and state_device_class
    )


def config_needs_device_registry(config: VisibilityConfig) -> bool:
    """Whether an enabled visibility config has a dimension that reads the device registry.

    The device registry only supplies the device-inherited area/labels consumed by
    the area/label exclude *and* allow dimensions (see ``entity_area`` /
    ``_effective_labels``). A disabled config, or an enabled one with none of those
    four dimensions set (the default), never touches it, so fetching it there is
    pure waste.
    """
    return config.enabled and bool(
        config.exclude_areas
        or config.exclude_labels
        or config.allow_areas
        or config.allow_labels
    )


def config_has_active_hide_dimensions(config: VisibilityConfig) -> bool:
    """Whether an enabled visibility config has any dimension that can hide.

    An ``enabled=True`` config with every dimension cleared (including
    ``exclude_categories=[]``) hides nothing, so a search needs no ``visibility``.
    Active is any ``exclude_categories`` entry (which ones Core has is the
    component's to say), ``exclude_hidden``, a deny/allow list, an area/label
    exclude/allow, or ``respect_assist_exposure``.
    """
    if not config.enabled:
        return False
    return bool(
        config.exclude_categories
        or config.exclude_hidden
        or config.deny_entity_ids
        or config.exclude_areas
        or config.exclude_labels
        or config.allow_entity_ids
        or config.allow_areas
        or config.allow_labels
        or config.respect_assist_exposure
    )


async def visibility_state_and_wire() -> tuple[bool, VisibilityWire | None, bool]:
    """Load the visibility config once and report ``(active, wire, enforce)``.

    The component ``search_visibility`` gate needs all three from one config
    snapshot; ``enforce`` says whether the active filter is in enforce mode.
    Reports ``(True, None, True)`` on a load error: the filter counts as
    active, with no config to serialize, so the component search runs without
    one and says so.
    """
    try:
        config = await asyncio.to_thread(load_visibility_config, get_data_dir())
    except Exception:  # noqa: BLE001
        return True, None, True
    active = config_has_active_hide_dimensions(config)
    return active, config.to_wire(), active and config.enforce


async def load_hidden_set(
    registry_result: object,
    states_result: object | None = None,
    client: Any | None = None,
    *,
    strict: bool = False,
) -> tuple[set[str], list[str]]:
    """Load the visibility config off-loop and resolve ``(hidden, warnings)``.

    The component resolves the set from Home Assistant's own registries. Without
    one the server resolves it from the snapshots the caller holds
    (:func:`_hidden_set_without_component`): ``states_result`` widens the
    allowlist to states-only entities.

    A config that cannot be loaded fails open: an empty hidden set and a warning,
    so a config problem never blanks the instance from the agent. A component
    that fails or is outdated raises its own ``ToolError``, unless
    ``legacy_component_fallback`` is on.

    ``strict`` (the enforcement middleware and the bulk selector) fails CLOSED
    instead: a config-load failure or any dimension that could not be applied
    raises :class:`VisibilityDataUnavailable` rather than returning a smaller
    set, so the enforcement path never leaks on degraded data. Benign notes
    (an ``exclude_categories`` entry the component says Core does not have)
    still warn, never raise.
    """
    try:
        config = await asyncio.to_thread(load_visibility_config, get_data_dir())
    except Exception as exc:
        if strict:
            raise VisibilityDataUnavailable(
                "entity visibility config could not be loaded"
            ) from exc
        logger.warning(
            "entity visibility config load failed; filter disabled", exc_info=True
        )
        return set(), [
            "Entity visibility config could not be loaded; the filter is disabled."
        ]
    if not config.enabled:
        return set(), []
    if client is not None:
        answer = await ask_component(
            client, "hidden_entities", visibility=config.to_wire()
        )
        if answer is not None:
            if strict and answer["degraded"]:
                raise VisibilityDataUnavailable(" ".join(answer["warnings"]))
            return set(answer["entity_ids"]), answer["warnings"]
    return await _hidden_set_without_component(
        registry_result, states_result, client, config, strict
    )


async def _needed_device_list(
    client: Any | None, config: VisibilityConfig, strict: bool
) -> object | None:
    """The device registry when an area/label dimension of ``config`` reads it.

    Strict, a list that cannot be read or holds a row without an id raises: an
    entity hidden only through its device would otherwise drop out of the set.
    """
    if client is None or not config_needs_device_registry(config):
        return None
    try:
        reply = await device_list_reply(client)
        rows = reply["result"] if reply.get("success") else None
    except Exception as exc:
        if strict:
            raise VisibilityDataUnavailable("device registry unusable") from exc
        logger.warning("visibility filter: device registry unreadable", exc_info=True)
        return None
    if strict and not (
        isinstance(rows, list)
        and all(isinstance(row, dict) and row.get("id") for row in rows)
    ):
        raise VisibilityDataUnavailable("device registry unusable")
    return reply


@no_component_only
async def _hidden_set_without_component(
    registry_result: object,
    states_result: object | None,
    client: Any | None,
    config: VisibilityConfig,
    strict: bool,
) -> tuple[set[str], list[str]]:
    """Resolve the hidden set from Core's lists, with the device registry
    fetched when ``config`` needs it. Assist exposure needs the component."""
    try:
        return hidden_entity_ids(
            registry_result,
            config,
            states_result,
            await _needed_device_list(client, config, strict),
            strict=strict,
        )
    except VisibilityDataUnavailable, ToolError:
        # Strict degradation from the pure resolver, or the component's own
        # error — propagate (fail closed).
        raise
    except Exception as exc:
        if strict:
            raise VisibilityDataUnavailable(
                "entity visibility hidden-set resolution failed"
            ) from exc
        logger.warning(
            "entity visibility resolution failed; filter disabled", exc_info=True
        )
        return set(), [
            "Entity visibility could not be resolved; the filter is disabled."
        ]
