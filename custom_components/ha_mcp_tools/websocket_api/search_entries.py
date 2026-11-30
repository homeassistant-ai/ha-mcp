"""Find literal entity references in integration settings without exposing values."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from homeassistant.core import HomeAssistant, valid_entity_id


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
    """Find every config entry, ignored and disabled ones included, whose stored
    data or options name ``entity_id`` as a whole word: in a value, a mapping
    key or a template. A stored value equal to a secret is skipped."""
    if not valid_entity_id(entity_id):
        partial_reasons.append(
            "Integration settings were not searched. Supply the full entity ID to find stored references, including references to a former ID."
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
