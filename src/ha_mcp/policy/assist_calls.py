"""What a policy rule can judge of an ``ha_call_assist`` call.

A target is whatever Assist matches: a friendly name, an area, a floor or no
target at all reaches entities the arguments do not name. As with
``ha_call_service``, a condition on the entity then holds in a require-approval
list and never in an allow list. So does one on a field sent blank, which Core
takes as not given, and one on the domain of a call that gives none, unless its
entity ID says it. The other fields are judged as sent.
"""

from __future__ import annotations

from typing import Any

from ..tools.smart_search.graph import is_entity_id_shaped
from .service_calls import UNSEEN

ASSIST_TOOL = "ha_call_assist"
# What the view adds to the arguments the tool takes.
VIEWED_ARGUMENT = "entity_id"


def _named_entity(args: dict[str, Any]) -> str | None:
    """The entity ID the call targets, if it names one. The component matches a
    name of that form to that entity only (``assist_control.py``), so a friendly
    name such as "node.js" cannot pass for one."""
    data = args.get("data")
    name = data.get("name") if isinstance(data, dict) else None
    return name if isinstance(name, str) and is_entity_id_shaped(name) else None


def reaches_unseen(args: dict[str, Any]) -> bool:
    """Whether the call acts on entities it does not name by ID."""
    return bool(args.get("tool")) and _named_entity(args) is None


def _is_blank(value: Any) -> bool:
    return value in (None, []) or (isinstance(value, str) and not value.strip())


def assist_call_view(args: dict[str, Any]) -> dict[str, Any]:
    """``args`` with the entity they target under ``entity_id`` too, where a
    rule for every tool reads it, or a stand-in there and in ``data.name`` for
    the entities only Assist knows."""
    if not args.get("tool"):
        return args
    entity_id = _named_entity(args)
    named = entity_id or UNSEEN
    data = args.get("data") or {}
    if not isinstance(data, dict):
        return {**args, VIEWED_ARGUMENT: named, "data": UNSEEN}
    given = {key: value for key, value in data.items() if not _is_blank(value)}
    domain = entity_id.partition(".")[0] if entity_id else UNSEEN
    return {
        **args,
        VIEWED_ARGUMENT: named,
        "data": {
            **dict.fromkeys(data, UNSEEN),
            "domain": domain,
            **given,
            "name": named,
        },
    }
