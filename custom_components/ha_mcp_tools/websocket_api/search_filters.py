"""The filters of Settings > Entities in the search command.

The page's own code applies those in ``PAGE_FILTERS`` (``search_page``); here are
their schema and what the page reads. The page resolves its device filter with
Core's related search, as ``device_filter`` is; ``disabled_by`` is Core's reason.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.homeassistant.exposed_entities import (
    KNOWN_ASSISTANTS,
    async_get_entity_settings,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.helpers.entity import entity_sources
from homeassistant.loader import Integration, async_get_integrations
from homeassistant.util.json import json_loads

from ..search_locations import warn_unknown
from .registry import _all_entity_entries, _reg_entity, _RegistryView, _state_json

# Each filter with the page's own key for it.
PAGE_FILTERS = {
    "status_filter": "ha-filter-states",
    "device_class_filter": "ha-filter-device-classes",
    "integration_filter": "ha-filter-integrations",
    "label_filter": "ha-filter-labels",
    "voice_assistant_filter": "ha-filter-voice-assistants",
}

SCHEMA: dict[Any, Any] = {
    # The registry's reason; includes disabled entities, as status "disabled" does.
    vol.Optional("disabled_by"): vol.In([d.value for d in er.RegistryEntryDisabler]),
    vol.Optional("device_filter"): [str],
    **{vol.Optional(name): [str] for name in PAGE_FILTERS},
    vol.Optional("voice_assistant_filter"): [vol.In(KNOWN_ASSISTANTS)],
}


def wants_disabled(params: Mapping[str, Any]) -> bool:
    return bool(params.get("disabled_by")) or "disabled" in params.get(
        "status_filter", ()
    )


async def unknown_value_warnings(
    hass: HomeAssistant, view: _RegistryView, params: Mapping[str, Any]
) -> list[str]:
    """A warning for each device, label and integration Core does not know."""
    warnings: list[str] = []
    for device_id in params.get("device_filter", ()):
        if view.device is not None and view.device.async_get(device_id) is None:
            warn_unknown(warnings, "device has this ID", device_id)
    for label_id in params.get("label_filter", ()):
        if lr.async_get(hass).async_get_label(label_id) is None:
            warn_unknown(warnings, "label has this ID", label_id)
    if wanted := params.get("integration_filter"):
        # An entity can outlive its integration, and name one no loader knows.
        used = {entry.platform for entry in _all_entity_entries(view)} | {
            source["domain"] for source in entity_sources(hass).values()
        }
        domains = [domain for domain in wanted if domain not in used]
        loaded = await async_get_integrations(hass, domains)
        for domain in domains:
            if not isinstance(loaded[domain], Integration):
                warn_unknown(warnings, "integration has this domain", domain)
    return warnings


def _exposed_to(hass: HomeAssistant, entity_id: str) -> dict[str, bool]:
    """The assistants an entity is exposed to, as Core's
    ``homeassistant/expose_entity/list`` gives them to the page."""
    try:
        settings = async_get_entity_settings(hass, entity_id)
    except HomeAssistantError:
        # Core knows no exposure setting of an entity it never stored one for.
        return {}
    return {a: True for a, s in settings.items() if s.get("should_expose")}


def page_data(
    hass: HomeAssistant,
    view: _RegistryView,
    entity_ids: Collection[str],
    filters: Mapping[str, list[str]],
) -> dict[str, Any]:
    """What Core sends the Entities page, for these entities."""
    sources = entity_sources(hass)
    entries = [entry for i in entity_ids if (entry := _reg_entity(view, i))]
    return {
        "states": _state_json([s for i in entity_ids if (s := hass.states.get(i))]),
        "entities": [
            json_loads(entry.partial_json_repr)
            for entry in entries
            if entry.partial_json_repr is not None
        ],
        "sources": {
            entity_id: {"domain": sources[entity_id]["domain"]}
            for entity_id in entity_ids
            if entity_id in sources
        },
        "exposed": {i: _exposed_to(hass, i) for i in entity_ids}
        if "voice_assistant_filter" in filters
        else {},
        "entries": [
            {"entry_id": entry.entry_id, "domain": entry.domain}
            for entry in hass.config_entries.async_entries()
        ],
        "filters": {PAGE_FILTERS[name]: values for name, values in filters.items()},
    }
