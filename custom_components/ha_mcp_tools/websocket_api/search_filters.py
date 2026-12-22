"""The filters of Settings > Entities, on an entity's state and registry entry.

The frontend applies them inside that page's own class, so there is no function
of it to run; each rule here is the page's. Its area and floor filter is
``area_filter``, its domain filter ``domain_filter``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components.homeassistant.exposed_entities import (
    KNOWN_ASSISTANTS,
    async_get_entity_settings,
)
from homeassistant.components.search import ItemType, Searcher
from homeassistant.const import ATTR_DEVICE_CLASS, ATTR_RESTORED, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State, split_entity_id
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import entity_sources

type _Entry = er.RegistryEntry | None

_STATUS: dict[str, Callable[[State | None, _Entry], bool]] = {
    "available": lambda state, _: bool(state and state.state != STATE_UNAVAILABLE),
    "unavailable": lambda state, _: bool(state and state.state == STATE_UNAVAILABLE),
    "enabled": lambda _, entry: not (entry and entry.disabled_by),
    "disabled": lambda _, entry: bool(entry and entry.disabled_by),
    "visible": lambda _, entry: not (entry and entry.hidden_by),
    "hidden": lambda _, entry: bool(entry and entry.hidden_by),
    "readonly": lambda _, entry: entry is None,
    "restored": lambda state, _: bool(state and state.attributes.get(ATTR_RESTORED)),
}


def _of_integration(
    hass: HomeAssistant, entity_id: str, entry: _Entry, domain: str
) -> bool:
    source = entity_sources(hass).get(entity_id)
    if source and source["domain"] == domain:
        return True
    if entry is None:
        return source is None and split_entity_id(entity_id)[0] == domain
    config_entry = entry.config_entry_id and hass.config_entries.async_get_entry(
        entry.config_entry_id
    )
    return entry.platform == domain or bool(
        config_entry and config_entry.domain == domain
    )


def _exposed(hass: HomeAssistant, entity_id: str, assistant: str) -> bool:
    try:
        settings = async_get_entity_settings(hass, entity_id)
    except HomeAssistantError:
        # Core knows no exposure setting of an entity it never stored one for.
        return False
    return bool(settings.get(assistant, {}).get("should_expose"))


SCHEMA: dict[Any, Any] = {
    # The registry's reason; includes disabled entities, as status "disabled" does.
    vol.Optional("disabled_by"): vol.In([d.value for d in er.RegistryEntryDisabler]),
    vol.Optional("status_filter"): vol.In(list(_STATUS)),
    vol.Optional("device_filter"): str,
    vol.Optional("device_class_filter"): str,
    vol.Optional("integration_filter"): str,
    vol.Optional("label_filter"): str,
    vol.Optional("voice_assistant_filter"): vol.In(KNOWN_ASSISTANTS),
}
_NAMES = tuple(str(key) for key in SCHEMA)


def entity_filters(params: dict[str, Any]) -> dict[str, str]:
    """The filters of this module that the command sets."""
    return {name: params[name] for name in _NAMES if params.get(name)}


def wants_disabled(filters: Mapping[str, str]) -> bool:
    return "disabled_by" in filters or filters.get("status_filter") == "disabled"


def entity_test(
    hass: HomeAssistant, filters: Mapping[str, str]
) -> Callable[[str, _Entry], bool]:
    """Whether an entity is in every filter."""
    device: set[str] = set()
    if device_id := filters.get("device_filter"):
        found = Searcher(
            hass, entity_sources(hass), include_disabled_entities=True
        ).async_search(ItemType.DEVICE, device_id)
        device = found.get(ItemType.ENTITY, set())
    tests: dict[str, Callable[[str, _Entry, str], bool]] = {
        "disabled_by": lambda _, entry, value: bool(
            entry and entry.disabled_by == value
        ),
        "status_filter": lambda entity_id, entry, value: _STATUS[value](
            hass.states.get(entity_id), entry
        ),
        "device_filter": lambda entity_id, _entry, _value: entity_id in device,
        "device_class_filter": lambda entity_id, _, value: bool(
            (state := hass.states.get(entity_id))
            and state.attributes.get(ATTR_DEVICE_CLASS) == value
        ),
        "integration_filter": lambda entity_id, entry, value: _of_integration(
            hass, entity_id, entry, value
        ),
        "label_filter": lambda _, entry, value: bool(entry and value in entry.labels),
        "voice_assistant_filter": lambda entity_id, _, value: _exposed(
            hass, entity_id, value
        ),
    }
    return lambda entity_id, entry: all(
        tests[name](entity_id, entry, value) for name, value in filters.items()
    )
