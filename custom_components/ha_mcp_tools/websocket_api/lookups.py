"""Single-object lookups: blueprint, device, enrichment and registry."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import voluptuous as vol
import yaml  # type: ignore[import-untyped]
from homeassistant.components import automation, script
from homeassistant.components.blueprint.const import DOMAIN as BLUEPRINT_DOMAIN
from homeassistant.components.homeassistant.const import DOMAIN as HA_DOMAIN
from homeassistant.components.scene import DOMAIN as SCENE_DOMAIN
from homeassistant.components.search import ItemType
from homeassistant.const import ATTR_FRIENDLY_NAME
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import floor_registry as fr
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.entity_component import DATA_INSTANCES

from ..component_command import ComponentCommand
from .registry import (
    _all_device_entries,
    _all_entity_entries,
    _device_dict_repr,
    _device_entry,
    _entity_partial_dict,
    _enum_value,
    _plainify,
    _reg_entity,
    _RegistryView,
    _resolve_registries,
    _substrate_unavailable,
)

# All ws_* modules log through the websocket_api logger, so one logger
# setting covers the whole command surface.
_LOGGER = logging.getLogger(__package__)


# =============================================================================
# ha_mcp_tools/blueprint_get
# =============================================================================
def _do_blueprint_get(
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    body: dict[str, Any] | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    """Return one installed blueprint as ``{metadata, config, yaml}``.

    core's ``blueprint/list`` returns only ``{metadata}`` (no triggers /
    conditions / actions / sequence, and never the file text). ``get`` uses this
    for a blueprint Core could not load or when ``blueprint_yaml`` is
    unavailable, and the pre-write snapshot always does. It reads the on-disk
    blueprint file once and
    returns both views of it: ``config`` is the parsed file (the server merges it
    additively over the ``blueprint/list`` metadata), ``metadata`` is its
    ``blueprint:`` section, and ``yaml`` is the raw text the server hands back for
    a round trip through ``blueprint/save``. Each is ``None`` when it could not be
    produced — a file that reads but does not parse still yields its ``yaml`` —
    and all three are ``None`` when the file is missing or the requested path
    escapes the jail (see :func:`_read_blueprint_file`).

    Pure: the blocking jail-resolve + file read + YAML parse run in the executor
    via :func:`_blueprint_get_prep`, which passes both views in.
    """
    if not isinstance(body, dict):
        return {"metadata": None, "config": None, "yaml": text}
    metadata = body.get("blueprint")
    return {
        "metadata": _plainify(metadata) if isinstance(metadata, dict) else None,
        "config": _plainify(body),
        "yaml": text,
    }


async def _blueprint_get_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Async pre-step for ``blueprint_get``: jail + read + parse off the loop.

    The path jail (symlink-safe ``Path.resolve`` containment), the ``open()`` and
    the YAML parse are all blocking filesystem work, so they run in the executor
    via :meth:`hass.async_add_executor_job` — keeping :func:`_do_blueprint_get` a
    pure assembler over the raw text and parsed body this returns (both ``None``
    on a failed read).
    """
    domain = msg["domain"]
    path = msg["path"]
    read = await hass.async_add_executor_job(_read_blueprint_file, hass, domain, path)
    return {"body": read.body, "text": read.text}


class _BlueprintFile(NamedTuple):
    """One blueprint file read once: its raw ``text`` and its parsed ``body``.

    ``text`` is ``None`` when the file could not be read at all; ``body`` is
    additionally ``None`` when it read but did not parse into a mapping.
    """

    text: str | None
    body: dict[str, Any] | None


_UNREADABLE_BLUEPRINT = _BlueprintFile(None, None)


def _read_blueprint_file(hass: HomeAssistant, domain: str, path: str) -> _BlueprintFile:
    """Resolve + jail + read + parse one blueprint YAML file, reading it once.

    Blueprint files live in the folder of Core's blueprint store for
    ``domain``. The requested
    ``path`` is joined under that root and resolved symlink-safe (mirrors the
    file-tool jail's ``_resolves_within`` — resolve the RAW input, following
    symlinks, THEN check containment, so ``<root>/<symlink>/..`` cannot escape). A
    path escaping the root — via ``..``, an absolute path, or a symlink — yields
    an empty result (rejected, never opened), as does a missing file, a non-file
    target, or a read error. A file that reads but does not parse into a mapping
    keeps its ``text`` and drops its ``body``, so the caller can still round-trip
    the exact bytes it holds.

    Parsed with :class:`_BlueprintLoader`: ``!input`` markers are preserved and
    every other custom tag (``!secret`` / ``!include`` / …) is neutralized to
    ``None``, so no resolved secret plaintext can ever enter the returned body
    (defense in depth — blueprints use ``!input``, not ``!secret``).
    """
    # The jail root comes from Core's store, never from the caller's string,
    # so a domain such as ``..`` finds no store and reads nothing.
    blueprints = (hass.data.get(BLUEPRINT_DOMAIN) or {}).get(domain)
    if blueprints is None:
        return _UNREADABLE_BLUEPRINT
    try:
        base = blueprints.blueprint_folder
        candidate = Path(path) if path.startswith("/") else base / path
        real = candidate.resolve()
        base_real = base.resolve()
    except OSError, ValueError:
        return _UNREADABLE_BLUEPRINT
    if not (real == base_real or real.is_relative_to(base_real)):
        return _UNREADABLE_BLUEPRINT
    try:
        text = real.read_text(encoding="utf-8")
    except OSError, ValueError:
        return _UNREADABLE_BLUEPRINT
    try:
        # Instance form (not yaml.load) mirrors the component's existing
        # _BindingsLoader usage; _BlueprintLoader is a SafeLoader subclass,
        # so no !!python/object can construct arbitrary types.
        loader = _BlueprintLoader(text)
        try:
            parsed = loader.get_single_data()
        finally:
            loader.dispose()
    except ValueError, yaml.YAMLError:
        return _BlueprintFile(text, None)
    return _BlueprintFile(text, parsed if isinstance(parsed, dict) else None)


def _construct_blueprint_input(loader: Any, node: Any) -> dict[str, str]:
    """Represent ``!input <name>`` as ``{"__input__": <name>}``.

    A JSON-safe, unambiguous marker of a blueprint input substitution point (the
    body is a display artifact, not a runnable config), so a consumer can see
    which fields an input fills without the tag crashing a plain safe-load.
    """
    return {"__input__": str(getattr(node, "value", ""))}


def _drop_blueprint_tag(loader: Any, tag_suffix: Any, node: Any) -> None:
    """Neutralize every non-``!input`` custom tag to ``None`` (never resolve it).

    ``!secret`` must never resolve to plaintext; ``!include`` / ``!env_var`` /
    unknown tags are irrelevant to a read-only body view. Mirrors the component's
    ``_ignore_unknown_tag`` pattern in ``__init__.py``.
    """
    return None


class _BlueprintLoader(yaml.SafeLoader):
    """SafeLoader for blueprint files: keep ``!input``, neutralize all other tags."""


_BlueprintLoader.add_constructor("!input", _construct_blueprint_input)
_BlueprintLoader.add_multi_constructor("!", _drop_blueprint_tag)


# =============================================================================
# ha_mcp_tools/device_get + ha_mcp_tools/device_list
# =============================================================================
def do_device_get(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return one device registry entry by id, optionally with its entities.

    ``{device: <DeviceEntry.dict_repr> | None}`` — a main or child device by id,
    and the emitted body is core's ``DeviceEntry.dict_repr`` returned UNMODIFIED —
    exactly the shape
    ``config/device_registry/list`` serializes (it sends
    ``json_bytes(entry.dict_repr)``), so a component-served record is byte-identical
    to one legacy list element by construction (the WS transport JSON-encodes the
    same dict with the same encoder). The body is never ``_plainify``'d: that would
    ``str()`` the ``disabled_by`` / ``entry_type`` enums to their repr instead of the
    wire value core's encoder emits, breaking parity. ``device`` is ``None`` when no
    such device exists — the server maps that onto its own not-found contract.

    When ``include_entities`` is set, a SIBLING ``entities`` key carries the device's
    entity-registry rows (``[<RegistryEntry.as_partial_dict>, ...]`` — the same shape
    and serialization ``config/entity_registry/list`` emits), so a single-device
    lookup no longer pulls the WHOLE entity registry to list one device's entities.
    ``er.async_entries_for_device`` is called with ``include_disabled_entities=True``
    to match what ``config/entity_registry/list`` returns (it lists disabled entities
    too). The DeviceEntry dict itself stays exactly the raw shape — the join is a
    sibling, so consumers keep their own transforms. The ``entities`` key is present
    only when requested. A found device comes with a sibling
    ``effective_area_id``, the area Core places it in: a child device without its
    own area sits in its parent's.
    """
    device_id = params.get("device_id")
    include_entities = params.get("include_entities", False)
    view = _resolve_registries(hass)
    entry = _device_entry(view, device_id)
    entry_row = _device_dict_repr(entry) if entry is not None else None
    result: dict[str, Any] = {"device": entry_row}
    if entry_row is not None:
        result["effective_area_id"] = dr.async_get_effective_area_id(hass, entry)
    if include_entities:
        result["entities"] = _device_entities(view, device_id) if device_id else []
    return result


def _do_device_list(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return every device registry entry as ``{devices: [row, ...]}``.

    The in-process equivalent of ``config/device_registry/list``: each row is
    core's ``DeviceEntry.dict_repr`` (same byte-parity rationale as
    :func:`do_device_get`) plus ``effective_area_id``, the area Core places the
    device in. An entry whose ``dict_repr`` is unavailable is skipped rather than
    emitted as a partial record.
    """
    view = _resolve_registries(hass)
    out: list[dict[str, Any]] = []
    for dev in _all_device_entries(view):
        repr_dict = _device_dict_repr(dev)
        if repr_dict is not None:
            out.append(
                {
                    **repr_dict,
                    "effective_area_id": dr.async_get_effective_area_id(hass, dev),
                }
            )
        else:
            _LOGGER.warning(
                "device_list: skipping device %r with unavailable dict_repr",
                getattr(dev, "id", None),
            )
    return {"devices": out}


def _device_entities(view: _RegistryView, device_id: str) -> list[dict[str, Any]]:
    """The device's entity-registry rows as ``config/entity_registry/list`` elements.

    Each row is core's ``RegistryEntry.as_partial_dict`` returned VERBATIM (the same
    shape + serialization ``config/entity_registry/list`` emits — it sends
    ``json_bytes(entry.partial_json_repr)`` over ``as_partial_dict``), so the
    server's device<->entity map builds identically off the join or the legacy list.
    A row whose ``as_partial_dict`` is unavailable is skipped.
    """
    out: list[dict[str, Any]] = []
    for entry in _entries_for_device(view, device_id):
        partial = _entity_partial_dict(entry)
        if partial is not None:
            out.append(partial)
    return out


def _entries_for_device(view: _RegistryView, device_id: str) -> list[Any]:
    """Entity-registry entries bound to ``device_id``, disabled ones INCLUDED.

    Delegates to core's ``er.async_entries_for_device`` (its device_id index) with
    ``include_disabled_entities=True`` so the result matches what
    ``config/entity_registry/list`` returns — that command lists disabled entities
    too, and dropping them would diverge the join from the legacy shape. Guarded
    against a missing registry / core drift (returns ``[]``).
    """
    reg = view.entity
    if reg is None or not device_id:
        return []
    try:
        entries = er.async_entries_for_device(
            reg, device_id, include_disabled_entities=True
        )
    except Exception:  # pragma: no cover - defensive; core drift  # noqa: BLE001
        return []
    return list(entries)


# =============================================================================
# ha_mcp_tools/entity_enrich
# =============================================================================
def _do_entity_enrich(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return the names, the effective area and ``has_entity_name`` of each id.

    ``{entities: {id: {effective_area_id, area, floor, labels, full_name,
    has_entity_name, friendly_name}}}``.
    ``effective_area_id`` is the area Core places the entity in: its own, its
    device's or the device's parent's; ``area`` and ``floor`` name it.
    ``labels`` names the entry's own labels, not its device's, so it matches the
    label ids in the entry's row. ``has_entity_name`` is the entry's, which Core
    leaves out of the row it sends. ``friendly_name`` is the state's attribute,
    ``None`` without one; the rest is read from the registries, so an entity
    without a state is enriched too. An id with no registry entry keeps empty /
    ``None`` registry fields, so the caller can pair the result back to its
    request by key.
    """
    return {
        "entities": {
            entity_id: _enriched(hass, entity_id) for entity_id in params["entity_ids"]
        }
    }


def _enriched(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    state = hass.states.get(entity_id)
    fields: dict[str, Any] = {
        "effective_area_id": None,
        "area": None,
        "floor": None,
        "labels": [],
        "full_name": None,
        "has_entity_name": None,
        "friendly_name": state.attributes.get(ATTR_FRIENDLY_NAME) if state else None,
    }
    entry = er.async_get(hass).async_get(entity_id)
    if entry is None:
        return fields
    area_id = er.async_get_effective_area_id(hass, entry)
    # An area or floor created without a name has an empty id, and keeps it.
    area = None if area_id is None else ar.async_get(hass).async_get_area(area_id)
    floor = None
    if area and area.floor_id is not None:
        floor = fr.async_get(hass).async_get_floor(area.floor_id)
    labels = lr.async_get(hass)
    return fields | {
        "effective_area_id": area_id,
        "area": area.name if area else None,
        "floor": floor.name if floor else None,
        "labels": [
            label.name
            for label_id in sorted(entry.labels)
            if (label := labels.async_get_label(label_id))
        ],
        "full_name": er.async_get_full_entity_name(hass, entry) or None,
        "has_entity_name": entry.has_entity_name,
    }


# =============================================================================
# ha_mcp_tools/entity_aliases
# =============================================================================
def _do_entity_aliases(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Core's names for each registered id, ``er.async_get_entity_aliases``: the
    entity's aliases, an alias that stands for its name given as that name.

    ``{aliases: {id: [...]}}``; an id with no registry entry is left out.
    """
    registry = er.async_get(hass)
    return {
        "aliases": {
            entity_id: er.async_get_entity_aliases(hass, entry)
            for entity_id in params.get("entity_ids") or []
            if (entry := registry.async_get(entity_id)) is not None
        }
    }


# =============================================================================
# ha_mcp_tools/registry_lookup
# =============================================================================
def _do_registry_lookup(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return entity-registry rows for entity_ids, one or several config
    entries, or unique_ids under Core's (domain, platform) key.

    Rows are core's ``RegistryEntry.as_partial_dict`` VERBATIM (the
    ``config/entity_registry/list`` shape, disabled entities included), so the
    consumers that parse that exact shape today read the component-served rows
    unchanged.

    * ``config_entry_id`` — scans the whole entity registry and returns EVERY
      entity bound to that entry (``{entities: [...]}``). It deliberately does
      NOT reuse :func:`_entities_by_config_entry` (single-valued — first entity
      only), so a multi-entity flow helper (a utility_meter and its tariff
      sub-entities) does not silently lose members.
    * ``config_entry_ids`` — like ``config_entry_id``, for several entries in
      one scan (``{entities: [...]}``, no ``missing``).
    * ``entity_ids`` — looks each up (``{entities: [...], missing: [...]}``); an
      id with no registry entry lands in ``missing`` rather than being dropped.
    * ``unique_ids`` with ``domain`` + ``platform`` — Core's own
      ``async_get_entity_id`` lookup for each (``{entities: [...], missing:
      [...]}``, ``missing`` holding the unique_ids Core has no entity for).

    Pure O(n)/O(id) in-memory registry reads. Exactly one target is meaningful —
    the schema rejects two being present; none present (or only an empty-string
    ``config_entry_id``, an empty list, or ``config_entry_ids`` holding only
    empty strings — no usable target) raises ``HomeAssistantError`` (see
    :func:`_registry_lookup_missing_target`) rather than silently returning an
    empty result the caller could mistake for "no matches".
    """
    config_entry_id = params.get("config_entry_id")
    entity_ids = params.get("entity_ids") or []
    unique_ids = params.get("unique_ids") or []
    config_entry_ids = frozenset(i for i in params.get("config_entry_ids") or () if i)
    if unique_ids and not params.get("platform"):
        raise _registry_lookup_missing_target()
    if not (config_entry_id or entity_ids or unique_ids or config_entry_ids):
        raise _registry_lookup_missing_target()

    if unique_ids:
        registry = er.async_get(hass)

        def by_unique_id(unique_id: str) -> Any:
            entity_id = registry.async_get_entity_id(
                params["domain"], params["platform"], unique_id
            )
            return registry.async_get(entity_id) if entity_id else None

        return _rows_or_missing(unique_ids, by_unique_id)

    view = _resolve_registries(hass)
    if config_entry_id or config_entry_ids:
        wanted = config_entry_ids or {config_entry_id}
        rows = [
            _entity_partial_dict(entry)
            for entry in _all_entity_entries(view)
            if getattr(entry, "config_entry_id", None) in wanted
        ]
        return {"entities": [row for row in rows if row is not None]}

    return _rows_or_missing(entity_ids, lambda entity_id: _reg_entity(view, entity_id))


def _rows_or_missing(keys: list[str], entry_of: Callable[[str], Any]) -> dict[str, Any]:
    """``{entities, missing}``: each key's registry row, or the key in ``missing``."""
    found: list[dict[str, Any]] = []
    missing: list[str] = []
    for key in keys:
        entry = entry_of(key)
        row = _entity_partial_dict(entry) if entry is not None else None
        if row is None:
            missing.append(key)
        else:
            found.append(row)
    return {"entities": found, "missing": missing}


def _registry_lookup_missing_target() -> Exception:
    """Build a ``HomeAssistantError`` for a target-less ``registry_lookup`` request.

    Raised so a request with no usable target — none of ``entity_ids``,
    ``config_entry_id``, ``config_entry_ids`` and ``unique_ids`` (with its
    ``domain`` and ``platform``), or only an empty ``config_entry_id``, an
    empty list, or ``config_entry_ids`` of empty strings — fails instead of
    returning ``{entities: [], missing: []}``, a shape indistinguishable from a
    genuine "nothing matched" result. (This is a deliberate divergence from
    ``config_entries``, whose empty-string ``entry_id`` is an authoritative empty
    result mirroring ``async_get_entry("")`` — a different, intentional semantic.)
    """
    err: Exception = HomeAssistantError(
        "ha_mcp_tools/registry_lookup requires a non-empty entity_ids, "
        "config_entry_id, config_entry_ids, or unique_ids with domain and platform"
    )
    return err


# =============================================================================
# ha_mcp_tools/entity_lookup
# =============================================================================
def _do_entity_lookup(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return registry entries whose ``unique_id`` matches (domain/platform narrow).

    ``{matches: [{entity_id, unique_id, platform, domain, config_entry_id,
    categories, disabled_by, hidden_by, loaded}]}``. ``loaded`` is whether the
    domain's entity component holds the entity: not for a disabled entry, one
    Core keeps only a restored placeholder state for (a removed YAML scene), or
    one a reload is re-adding. Scans the entity registry for every
    entry whose ``unique_id`` equals the requested one, optionally narrowed by
    ``domain`` (the entity's own domain, from its entity_id) and ``platform``
    (the owning integration); ``config_scene`` sets both, to the scenes of the
    ``homeassistant`` platform (the scene editor's, and any YAML scene with an
    ``id``). Multiple matches across platforms are all returned
    — the server picks. ``categories`` mirrors ``as_partial_dict``'s
    ``dict(entry.categories)``; ``disabled_by`` / ``hidden_by`` are unwrapped to
    their wire strings. In-process, so the read is authoritative immediately (no
    registry-write settle retry).

    An entity registry that could not be read RAISES ``HomeAssistantError`` rather
    than returning ``{matches: []}`` — a well-formed empty the server can't
    tell from a genuine "no entry with that unique_id". A present-but-empty registry
    still returns ``{matches: []}`` (correct: no match).
    """
    unique_id = params.get("unique_id")
    domain = params.get("domain")
    platform = params.get("platform")
    if params.get("config_scene"):
        # As Core's scene config view looks a scene up by its key.
        domain, platform = SCENE_DOMAIN, HA_DOMAIN
    view = _resolve_registries(hass)
    if view.entity is None:
        raise _substrate_unavailable("entity registry")
    components = hass.data.get(DATA_INSTANCES, {})
    matches: list[dict[str, Any]] = []
    for entry in _all_entity_entries(view):
        if getattr(entry, "unique_id", None) != unique_id:
            continue
        entity_id = getattr(entry, "entity_id", "") or ""
        ent_domain = entity_id.split(".")[0] if "." in entity_id else ""
        if domain is not None and ent_domain != domain:
            continue
        if platform is not None and getattr(entry, "platform", None) != platform:
            continue
        component = components.get(ent_domain)
        matches.append(
            {
                "entity_id": entity_id,
                "unique_id": getattr(entry, "unique_id", None),
                "platform": getattr(entry, "platform", None),
                "domain": ent_domain,
                "config_entry_id": getattr(entry, "config_entry_id", None),
                "categories": _plainify(getattr(entry, "categories", None) or {}),
                "disabled_by": _enum_value(getattr(entry, "disabled_by", None)),
                "hidden_by": _enum_value(getattr(entry, "hidden_by", None)),
                "loaded": component is not None
                and component.get_entity(entity_id) is not None,
            }
        )
    return {"matches": matches}


# =============================================================================
# ha_mcp_tools/entity_users
# =============================================================================
def _do_entity_users(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """The automations and scripts referencing ``entity_id``, keyed as Core's
    ``search/related`` keys them: the same reads its search makes for a scene."""
    entity_id = params["entity_id"]
    return {
        ItemType.AUTOMATION: sorted(
            automation.automations_with_entity(hass, entity_id)
        ),
        ItemType.SCRIPT: sorted(script.scripts_with_entity(hass, entity_id)),
    }


async def _blueprint_get(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_blueprint_get(hass, msg, **await _blueprint_get_prep(hass, msg))


async def _device_get(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return do_device_get(hass, msg)


async def _device_list(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_device_list(hass, msg)


async def _entity_enrich(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_entity_enrich(hass, msg)


async def _entity_aliases(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_entity_aliases(hass, msg)


async def _entity_lookup(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_entity_lookup(hass, msg)


async def _entity_users(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_entity_users(hass, msg)


async def _registry_lookup(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_registry_lookup(hass, msg)


FLAGS: tuple[str, ...] = (
    # Return the blueprint's raw file text in yaml.
    "blueprint_text",
    # Include child devices and resolve their inherited areas in registry reads.
    "device_registry_child_semantics",
    # Return Core's effective_area_id for devices and entities, including in overview.
    "effective_area_ids",
    # Return Core's composed entity name as full_name.
    "entity_enrich_full_name",
    # Return has_entity_name, friendly_name and only the entity's own labels.
    "entity_enrich_has_entity_name",
    # Report whether the domain's entity component holds each match.
    "entity_lookup_loaded",
    # Restrict config_scene matches to scenes on the homeassistant platform.
    "entity_lookup_config_scene",
    # Accept unique_ids (with domain and platform) and config_entry_ids targets in registry_lookup.
    "registry_lookup_keys",
)

COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="blueprint_get",
        schema={
            # Any string: the read answers only for a domain Core keeps blueprints for.
            vol.Required("domain"): str,
            vol.Required("path"): str,
        },
        handler=_blueprint_get,
        capability="blueprint_get",
    ),
    ComponentCommand(
        name="device_get",
        schema={
            vol.Required("device_id"): str,
            vol.Optional("include_entities", default=False): bool,
        },
        handler=_device_get,
        capability="device_get",
    ),
    ComponentCommand(
        name="device_list",
        schema={},
        handler=_device_list,
        capability="device_list",
    ),
    ComponentCommand(
        name="entity_enrich",
        schema={
            vol.Required("entity_ids"): [str],
        },
        handler=_entity_enrich,
        capability="entity_enrich",
    ),
    ComponentCommand(
        name="entity_aliases",
        schema={
            vol.Required("entity_ids"): [str],
        },
        handler=_entity_aliases,
        capability="entity_aliases",
    ),
    ComponentCommand(
        name="entity_lookup",
        schema={
            vol.Required("unique_id"): str,
            vol.Optional("domain"): vol.Any(str, None),
            vol.Optional("platform"): vol.Any(str, None),
            vol.Optional("config_scene"): bool,
        },
        handler=_entity_lookup,
        capability="entity_lookup",
    ),
    ComponentCommand(
        name="entity_users",
        schema={
            vol.Required("entity_id"): str,
        },
        handler=_entity_users,
        capability="entity_users",
    ),
    ComponentCommand(
        name="registry_lookup",
        schema={
            # One target; the handler also rejects a request with none.
            vol.Exclusive("entity_ids", "target"): [str],
            vol.Exclusive("config_entry_id", "target"): str,
            vol.Exclusive("config_entry_ids", "target"): [str],
            # Core's own lookup key, ``async_get_entity_id(domain, platform, unique_id)``.
            vol.Exclusive("unique_ids", "target"): [str],
            vol.Inclusive("domain", "unique_id_key"): str,
            vol.Inclusive("platform", "unique_id_key"): str,
        },
        handler=_registry_lookup,
        capability="registry_lookup",
    ),
)
