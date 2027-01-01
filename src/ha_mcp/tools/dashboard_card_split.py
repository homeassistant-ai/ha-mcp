"""Split a dashboard card into its own text and the cards nested in it."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Card slots (issue #1599) are a discovery heuristic, not an HA contract: HA has
# no nested-card map, and each card decides what its keys mean. These are the
# keys HA's stack/conditional/entity-filter cards and common custom cards use,
# recognised at any depth (``groups[].cards[].card``; #2694): ``cards`` (list),
# ``card`` (dict or list), and ``custom_fields`` / ``states`` (name -> card
# map). A typed dict in a slot is walked as a card; anything else, a typed dict
# elsewhere or a slot key in another shape, is the owning card's option:
# ``query`` reads its text, but entity_id/card_type/heading do not match it.
_NESTED_CARDS_KEY = "cards"
_NESTED_CARD_KEY = "card"
_NESTED_CUSTOM_FIELDS_KEY = "custom_fields"
_NESTED_STATES_KEY = "states"
# Bound on non-card nesting inside one card, which keeps the recursive split far
# below Python's recursion limit even at the card search's MAX_CARD_DEPTH.
_MAX_NODE_DEPTH = 100


def _py_key(name: str) -> str:
    """Render a mapping key as a Python subscript segment (``['name']``).

    ``repr`` quotes and escapes the key, so a name containing a quote (e.g.
    ``o'brien``) yields a valid literal; a raw ``['{name}']`` interpolation would
    splice an unterminated string into ``python_transform``.
    """
    return f"[{name!r}]"


def _jq_key(name: str) -> str:
    """Render a mapping key as a jq path segment.

    Identifier-safe keys use dot notation (``.name``); any other key (a dot, a
    space, a quote) is emitted as a bracketed JSON string (``["weird.key"]``) so
    jq does not read an embedded dot as further nesting.
    """
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        return f".{name}"
    return f"[{json.dumps(name)}]"


def _log_non_str_key(container_key: str, name: object, jq_prefix: str) -> None:
    """Breadcrumb a non-string mapping key under a card-bearing container.

    Dashboard config arrives as JSON, so keys are normally strings; a non-string
    key (from a corrupted or hand-edited config) cannot form a valid path, so the
    entry is skipped rather than crashing the walk via ``_jq_key`` / ``_py_key``.
    """
    logger.debug(
        "Card-search skipping non-string %s key at %s (%r, %s)",
        container_key,
        jq_prefix,
        name,
        type(name).__name__,
    )


@dataclass(slots=True)
class CardSplit:
    """A card's own string leaves, the cards below it, and where descent stopped."""

    leaves: list[tuple[str, str]] = field(default_factory=list)
    cards: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    cut: list[str] = field(default_factory=list)


def split_card_node(
    node: Any, path: tuple[str, str], key: str, out: CardSplit, depth: int = 0
) -> None:
    """Split a card's subtree into its own leaves and the cards below it.

    ``path`` is the (jq, python) suffix of ``node``. Every dict and list is
    descended, down to ``_MAX_NODE_DEPTH`` levels (deeper subtrees are recorded
    in ``out.cut``); a typed dict in a card slot goes to ``out.cards`` with its
    paths instead of contributing leaves. Leaves are strings (scalars as ``str()``)
    and carry their nearest dict key
    (a ``custom_fields`` / ``states`` value carries its name).
    """
    jq, py = path
    if isinstance(node, str):
        if node:
            out.leaves.append((key, node))
        return
    if isinstance(node, (bool, int, float)):
        out.leaves.append((key, str(node)))
        return
    if not isinstance(node, (list, dict)):
        return
    if depth > _MAX_NODE_DEPTH:
        out.cut.append(jq)
        return
    if isinstance(node, list):
        for i, item in enumerate(node):
            split_card_node(item, (f"{jq}[{i}]", f"{py}[{i}]"), key, out, depth + 1)
        return
    for k, v in node.items():
        if isinstance(k, str):
            _split_card_entry(k, v, path, out, depth + 1)
        else:
            _log_non_str_key("card", k, jq)


def _split_card_entry(
    key: str, value: Any, path: tuple[str, str], out: CardSplit, depth: int
) -> None:
    """``split_card_node`` for one ``key: value`` entry of a dict at ``path``."""
    child_jq, child_py = f"{path[0]}{_jq_key(key)}", f"{path[1]}{_py_key(key)}"
    slots = _card_slots(key, value, child_jq)
    if slots is None:
        split_card_node(value, (child_jq, child_py), key, out, depth)
        return
    for jq_seg, py_seg, leaf_key, item in slots:
        item_path = (f"{child_jq}{jq_seg}", f"{child_py}{py_seg}")
        if isinstance(item, dict) and "type" in item:
            out.cards.append((*item_path, item))
        else:
            split_card_node(item, item_path, leaf_key, out, depth)


def _card_slots(
    key: str, value: Any, jq: str
) -> list[tuple[str, str, str, Any]] | None:
    """``(jq segment, python segment, leaf key, item)`` per slot.

    ``None`` when ``key: value`` holds no card slots.
    """
    if key in (_NESTED_CARDS_KEY, _NESTED_CARD_KEY) and isinstance(value, list):
        return [(f"[{i}]", f"[{i}]", key, item) for i, item in enumerate(value)]
    if key == _NESTED_CARD_KEY and isinstance(value, dict):
        return [("", "", key, value)]
    if key in (_NESTED_CUSTOM_FIELDS_KEY, _NESTED_STATES_KEY) and isinstance(
        value, dict
    ):
        slots: list[tuple[str, str, str, Any]] = []
        for name, item in value.items():
            if isinstance(name, str):
                slots.append((_jq_key(name), _py_key(name), name, item))
            else:
                _log_non_str_key(key, name, jq)
        return slots
    return None


def split_badge(badge: Any, out: CardSplit) -> None:
    """``split_card_node`` for a badge, folding any card nested in it into its leaves.

    A badge is one match, so text under a card it holds is the badge's own.
    """
    split_card_node(badge, ("", ""), "badges", out)
    while out.cards:
        jq, py, card = out.cards.pop()
        split_card_node(card, (jq, py), "", out)
