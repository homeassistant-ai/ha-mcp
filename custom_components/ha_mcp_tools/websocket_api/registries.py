"""The ``registries`` and ``registry_fields`` read commands."""

from __future__ import annotations

import dataclasses
import json
from datetime import datetime
from typing import Any

import attr
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes

from ..component_command import ComponentCommand
from .constants import REGISTRY_KINDS
from .registry import (
    _all_area_entries,
    _all_floor_entries,
    _all_label_entries,
    _device_entry,
    _resolve_registries,
)


# =============================================================================
# ha_mcp_tools/registries
# =============================================================================
def _do_registries(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Return the requested registries as Core's own ``config/<x>_registry/list`` rows.

    ``{areas: [...], floors: [...], labels: [...], categories: {scope: [...]}}`` —
    only the requested ``registries`` keys are present. Each row is the one Core's
    WebSocket list sends (``AreaEntry.json_fragment`` for an area, the config
    component's ``_entry_dict`` for the rest), so a field Core adds reaches the
    caller without a change here. Those ``_entry_dict`` functions are private to
    Core: if a release drops one, the import error fails this command.

    ``category`` is scoped: ``category_scopes`` names which scopes to list (a
    ``{scope: [rows]}`` map, empty without one). The category registry is imported
    function-locally (not needed at module top).
    Pure in-memory reads over the resolved registries.
    """
    requested = params.get("registries") or []
    category_scopes = params.get("category_scopes") or []
    view = _resolve_registries(hass)
    result: dict[str, Any] = {}
    if "area" in requested:
        result["areas"] = [_area_row(a) for a in _all_area_entries(view)]
    if "floor" in requested:
        from homeassistant.components.config.floor_registry import (
            _entry_dict as floor_row,
        )

        result["floors"] = [floor_row(f) for f in _all_floor_entries(view)]
    if "label" in requested:
        from homeassistant.components.config.label_registry import (
            _entry_dict as label_row,
        )

        result["labels"] = [label_row(x) for x in _all_label_entries(view)]
    if "category" in requested:
        result["categories"] = _category_rows(hass, category_scopes)
    return result


# =============================================================================
# ha_mcp_tools/registry_fields
# =============================================================================
def _do_registry_fields(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """Name the fields Core's commands take for a registry, and how Core keeps
    the fields of one of its entries.

    Returns ``update_fields`` and ``create_fields`` (the keys of the schemas
    Core registered for ``config/<registry>_registry/update`` and
    ``.../create``, without ``id`` and ``type``; ``create_fields`` is ``None``
    without a create command), and with ``item_id`` the entry's
    ``set_fields`` (declared fields holding a ``set`` or ``frozenset``) and
    ``stamped_fields`` (declared ``datetime`` fields ``update_fields`` does not
    name). Both are ``None`` without ``item_id``, for a category without its
    ``scope``, or when Core holds no such entry. All lists are sorted.

    Only declared fields are named (read by attribute); a row key that is a
    property, such as a device's deprecated ``config_entries``, is never
    named, since reading it reports its use.
    """
    kind = params["registry"]
    update_fields = _command_fields(hass, f"config/{kind}_registry/update")
    assert update_fields is not None  # the config integration is a dependency
    result: dict[str, Any] = {
        "update_fields": update_fields,
        "create_fields": _command_fields(hass, f"config/{kind}_registry/create"),
        "set_fields": None,
        "stamped_fields": None,
    }
    item_id = params.get("item_id")
    if item_id is None:
        return result
    entry = _registry_entry(hass, kind, item_id, params.get("scope"))
    if entry is None:
        return result
    values = {
        field.name: getattr(entry, field.name) for field in declared_fields(entry)
    }
    result["set_fields"] = sorted(
        name for name, value in values.items() if isinstance(value, (set, frozenset))
    )
    result["stamped_fields"] = sorted(
        name
        for name, value in values.items()
        if isinstance(value, datetime) and name not in update_fields
    )
    return result


def _command_fields(hass: HomeAssistant, command: str) -> list[str] | None:
    """The keys of the schema Core registered for ``command``, without the
    transport keys ``id`` and ``type``; None when Core registers no such
    command."""
    registered = (hass.data.get("websocket_api") or {}).get(command)
    if registered is None:
        return None
    return sorted({str(key) for key in registered[1].schema} - {"id", "type"})


def _registry_entry(hass: HomeAssistant, kind: str, item_id: str, scope: Any) -> Any:
    """Core's entry of ``kind`` with ``item_id``, None when Core holds none."""
    if kind == "category":
        return _category_registry(hass).async_get_category(
            scope=scope, category_id=item_id
        )
    view = _resolve_registries(hass)
    registry = getattr(view, kind)
    if kind == "device":
        return _device_entry(view, item_id)
    getter = "async_get" if kind == "entity" else f"async_get_{kind}"
    return getattr(registry, getter)(item_id)


def declared_fields(entry: Any) -> Any:
    """The fields a registry entry's class declares (attrs or dataclass). Test
    seam: a test replaces it to stand for a Core release whose entry keeps a
    field differently (a list where today's keeps a set)."""
    cls = type(entry)
    return attr.fields(cls) if attr.has(cls) else dataclasses.fields(cls)


def _area_row(area: Any) -> dict[str, Any]:
    """One area as Core's ``AreaEntry.json_fragment`` row."""
    # An ``orjson.Fragment`` exposes no bytes; serializing it yields them.
    row: dict[str, Any] = json.loads(json_bytes(area.json_fragment))
    return row


def _category_rows(hass: HomeAssistant, scopes: list[str]) -> dict[str, Any]:
    """``{scope: [category rows]}`` for each requested scope."""
    registry = _category_registry(hass)
    from homeassistant.components.config.category_registry import (
        _entry_dict as category_row,
    )

    return {
        scope: [category_row(c) for c in registry.async_list_categories(scope=scope)]
        for scope in scopes
    }


def _category_registry(hass: HomeAssistant) -> Any:
    """The category registry (imported function-locally). Test seam."""
    from homeassistant.helpers import category_registry as cr

    return cr.async_get(hass)


async def _registries(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_registries(hass, msg)


async def _registry_fields(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_registry_fields(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="registries",
        schema={
            vol.Required("registries"): [vol.In(REGISTRY_KINDS)],
            vol.Optional("category_scopes"): [str],
        },
        handler=_registries,
    ),
    ComponentCommand(
        name="registry_fields",
        schema={
            vol.Required("registry"): vol.In(("device", "entity", *REGISTRY_KINDS)),
            vol.Optional("item_id"): str,
            vol.Optional("scope"): str,
        },
        handler=_registry_fields,
    ),
)
