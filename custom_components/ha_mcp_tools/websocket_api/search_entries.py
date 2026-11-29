"""Find references to known entities in integration settings without exposing values."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, valid_entity_id
from homeassistant.helpers import entity_registry as er


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            yield from _strings(item)


def entry_references(
    hass: HomeAssistant,
    entity_id: str,
    secret_values: frozenset[str],
    omit: Callable[[Any], bool] | None,
    partial_reasons: list[str],
) -> Iterator[dict[str, Any]]:
    """Match a whole entity ID, including literal references inside a template."""
    if not valid_entity_id(entity_id) or (
        hass.states.get(entity_id) is None
        and er.async_get(hass).async_get(entity_id) is None
    ):
        partial_reasons.append(
            "Integration settings were not searched. Supply the full ID of an entity in Home Assistant's state machine or entity registry."
        )
        return
    if entity_id in secret_values or (omit and omit(entity_id)):
        return
    reference = re.compile(rf"(?<!\w){re.escape(entity_id)}(?!\w)")
    for entry in hass.config_entries.async_entries(
        include_ignore=True, include_disabled=True
    ):
        settings = (entry.data, entry.options)
        if not any(
            reference.search(value)
            for value in _strings(settings)
            if value not in secret_values
        ):
            continue
        if omit and omit((entry.title, settings)):
            continue
        yield {
            "domain": entry.domain,
            "entry_id": entry.entry_id,
            "title": entry.title,
            "match_in_config": True,
            "score": 100,
        }
