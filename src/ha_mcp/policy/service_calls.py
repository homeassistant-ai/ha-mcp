"""What a policy rule can judge of an ``ha_call_service`` call.

A rule on an entity reads ``args.entity_id``, but the tool also takes entities
in ``target`` and ``data``, and Home Assistant finds more while the call runs.
A group counts as the entity it is: a rule on a member does not see a call on
the group.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

SERVICE_TOOL = "ha_call_service"

# In ``target`` every other key reaches entities no rule sees.
_SEEN_TARGET_KEYS = frozenset({"entity_id", "exclude"})
# ``data`` holds the service's own fields too, so there the keys are listed.
_EXPANDED_KEYS = frozenset({"area_id", "device_id", "floor_id", "label_id"})


class _Unseen:
    """Stands in a view for entities only known once the call runs."""


_UNSEEN = _Unseen()


def service_call_view(call: dict[str, Any]) -> dict[str, Any]:
    """``call`` with every entity it names under ``entity_id``, which also holds
    a stand-in, there and in ``target`` and ``data``, for the entities the call
    reaches by other means."""
    if call.get("ws_command"):
        return call
    blocks = {
        key: call[key] for key in ("target", "data") if isinstance(call.get(key), dict)
    }
    named = [
        source["entity_id"]
        for source in (call, *blocks.values())
        if source.get("entity_id")
    ]
    if (
        not all(map(_names_entities, named))
        or blocks.get("target", {}).keys() - _SEEN_TARGET_KEYS
        or blocks.get("data", {}).keys() & _EXPANDED_KEYS
        or hides_what_it_holds(blocks.get("data"))
    ):
        named.append(_UNSEEN)
    if not named:
        return call
    entity_id = named[0] if len(named) == 1 else named
    view = {**call, "entity_id": entity_id}
    if _UNSEEN in named:
        view |= {
            key: {**block, "entity_id": entity_id}
            for key, block in blocks.items()
            if key == "target" or block.keys() & (_EXPANDED_KEYS | {"entity_id"})
        }
    return view


def _names_entities(value: Any) -> bool:
    """Whether ``value`` holds only ``domain.object_id`` names: "all" and an
    entity registry id reach an entity without naming it."""
    if isinstance(value, list):
        return all(map(_names_entities, value))
    return isinstance(value, str) and all("." in part for part in value.split(","))


def hides_what_it_holds(value: Any) -> bool:
    """Whether a path cannot be followed into ``value``: a stand-in, or a
    template, which text with a brace may be, in its place or as one of its keys."""
    if isinstance(value, dict):
        return any("{" in key for key in value)
    return "{" in value if isinstance(value, str) else value is _UNSEEN


def holds_unseen(values: Iterable[Any]) -> bool:
    """Whether a value, or one inside it, is only known once the call runs."""
    return any(
        hides_what_it_holds(value)
        or (isinstance(value, dict) and holds_unseen(value.values()))
        or (isinstance(value, (list, tuple)) and holds_unseen(value))
        for value in values
    )
