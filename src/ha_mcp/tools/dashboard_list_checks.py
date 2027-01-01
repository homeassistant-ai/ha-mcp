"""List-shape checks for Lovelace dashboard configs and JSON Patch edits (issue #2548).

Covers only the positions the frontend types as arrays: ``views`` and view
``cards`` / ``sections`` / ``badges``, and section ``cards``. A card's own
options are the card's to judge: the component's save reports what the
installed frontend shows for it. Without the component, the ``cards`` of core
stack cards are checked before the save (:func:`reject_malformed_card_lists`).
"""

import re
from collections.abc import Iterator
from typing import Any, Literal

from .coercion import loads_if_json_container_str
from .helpers import reject_malformed_list_fields
from .no_component import no_component_only

_Source = Literal["config", "patch", "python_transform"]


def _items(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _collect_section_lists(section: Any, path: str, fields: dict[str, Any]) -> None:
    if isinstance(section, dict):
        fields[f"{path}.cards"] = section.get("cards")


def _collect_view_lists(view: Any, path: str, fields: dict[str, Any]) -> None:
    if not isinstance(view, dict):
        return
    for key in ("cards", "sections", "badges"):
        fields[f"{path}.{key}"] = view.get(key)
    for i, section in enumerate(_items(view.get("sections"))):
        _collect_section_lists(section, f"{path}.sections[{i}]", fields)


_LIST_ITEM_COLLECTORS = {
    "views": _collect_view_lists,
    "sections": _collect_section_lists,
}


def reject_malformed_dashboard_lists(
    config: dict[str, Any],
    url_path: str,
    *,
    source: Literal["config", "patch", "python_transform"] = "config",
) -> None:
    """Check the list positions the frontend types as arrays (issue #2548).

    Home Assistant saves any value here, and the frontend calls ``.map`` on it.
    """
    views = config.get("views")
    fields: dict[str, Any] = {"views": views}
    for i, view in enumerate(_items(views)):
        _collect_view_lists(view, f"views[{i}]", fields)
    reject_malformed_list_fields(
        fields, tuple(fields), {"url_path": url_path}, source=source
    )


def reject_malformed_view_lists(view: Any, url_path: str, *, source: _Source) -> None:
    """:func:`reject_malformed_dashboard_lists` for one view on its own."""
    fields: dict[str, Any] = {}
    _collect_view_lists(view, "view", fields)
    reject_malformed_list_fields(
        fields, tuple(fields), {"url_path": url_path}, source=source
    )


def reject_malformed_dashboard_config(config: Any, url_path: str) -> None:
    """Check a replacement config, whether it arrived as a dict or a JSON string."""
    try:
        parsed = loads_if_json_container_str(config)
    except ValueError:
        return  # Malformed JSON is reported by the tool's own config parse.
    if isinstance(parsed, dict):
        reject_malformed_dashboard_lists(parsed, url_path)


# JSON Patch paths whose value has a known dashboard shape: a typed list, or one item of it.
_PATCH_LIST_PATH = re.compile(
    r"/(views)|/views/\d+/(cards|sections|badges)|/views/\d+/sections/\d+/(cards)"
)
_PATCH_ITEM_PATH = re.compile(r"/(views)/(?:\d+|-)|/views/\d+/(sections)/(?:\d+|-)")


def reject_malformed_dashboard_patch(
    patch: list[dict[str, Any]], url_path: str
) -> None:
    """Apply the list check to add/replace values before the patch is applied."""
    fields: dict[str, Any] = {}
    for n, op in enumerate(patch):
        if not isinstance(op, dict) or op.get("op") not in ("add", "replace"):
            continue
        path, value = str(op.get("path", "")), op.get("value")
        label = f"patch[{n}].value ({path})"
        if path == "" and isinstance(value, dict):
            fields[f"{label}.views"] = value.get("views")
            for i, view in enumerate(_items(value.get("views"))):
                _collect_view_lists(view, f"{label}.views[{i}]", fields)
        elif match := _PATCH_LIST_PATH.fullmatch(path):
            kind = next(k for k in match.groups() if k)
            fields[label] = value
            collect = _LIST_ITEM_COLLECTORS.get(kind)
            if collect is not None:
                for i, item in enumerate(_items(value)):
                    collect(item, f"{label}[{i}]", fields)
        elif match := _PATCH_ITEM_PATH.fullmatch(path):
            kind = next(k for k in match.groups() if k)
            _LIST_ITEM_COLLECTORS[kind](value, label, fields)
    reject_malformed_list_fields(
        fields, tuple(fields), {"url_path": url_path, "action": "patch"}, source="patch"
    )


def _view_cards(view: Any, path: str) -> Iterator[tuple[Any, str]]:
    """Each card ``view`` or one of its sections lists, with its path."""
    if not isinstance(view, dict):
        return
    for i, card in enumerate(_items(view.get("cards"))):
        yield card, f"{path}.cards[{i}]"
    for n, section in enumerate(_items(view.get("sections"))):
        if isinstance(section, dict):
            for i, card in enumerate(_items(section.get("cards"))):
                yield card, f"{path}.sections[{n}].cards[{i}]"


def _patch_value_cards(patch: list[dict[str, Any]]) -> Iterator[tuple[Any, str]]:
    """Each card an add/replace value of ``patch`` holds, with its label."""
    for n, op in enumerate(patch):
        if not isinstance(op, dict) or op.get("op") not in ("add", "replace"):
            continue
        path, value = str(op.get("path", "")), op.get("value")
        label = f"patch[{n}].value ({path})"
        if path == "" and isinstance(value, dict):
            for v, view in enumerate(_items(value.get("views"))):
                yield from _view_cards(view, f"{label}.views[{v}]")
        elif match := _PATCH_LIST_PATH.fullmatch(path):
            kind = next(k for k in match.groups() if k)
            for i, item in enumerate(_items(value)):
                yield from _item_cards(kind, item, f"{label}[{i}]")
        elif match := _PATCH_CARD_ITEM_PATH.fullmatch(path):
            kind = next(k for k in match.groups() if k)
            yield from _item_cards(kind, value, label)


def _item_cards(kind: str, item: Any, path: str) -> Iterator[tuple[Any, str]]:
    """The cards one view, section or card ``item`` holds at its own level."""
    if kind == "views":
        yield from _view_cards(item, path)
    elif kind == "sections" and isinstance(item, dict):
        for i, card in enumerate(_items(item.get("cards"))):
            yield card, f"{path}.cards[{i}]"
    elif kind == "cards":
        yield item, path


# A patch path writing one view, section or card.
_PATCH_CARD_ITEM_PATH = re.compile(
    r"/(views)/(?:\d+|-)|/views/\d+/(sections)/(?:\d+|-)"
    r"|/views/\d+/(?:sections/\d+/)?(cards)/(?:\d+|-)"
)
# Paths inside a card: whether ``cards`` there is a core list depends on the card type.
_PATCH_INSIDE_CARD_PATH = re.compile(r"/views/\d+/(?:sections/\d+/)?cards/\d+/.+")


def _reject_stack_card_lists(
    roots: Iterator[tuple[Any, str]], context: dict[str, Any], source: _Source
) -> None:
    """Refuse a core stack card (also inside a core wrapper card) under
    ``roots`` whose ``cards`` is not a list."""
    # Core stack cards; custom cards may give ``cards`` any shape, so they are skipped.
    stack_card_types = frozenset({"vertical-stack", "horizontal-stack", "grid"})
    # Core cards that wrap one card under ``card``.
    card_wrapper_types = frozenset({"conditional", "entity-filter"})
    fields: dict[str, Any] = {}

    def collect(card: Any, path: str) -> None:
        if not isinstance(card, dict):
            return
        if card.get("type") in card_wrapper_types:
            collect(card.get("card"), f"{path}.card")
        elif card.get("type") in stack_card_types:
            fields[f"{path}.cards"] = card.get("cards")
            for i, child in enumerate(_items(card.get("cards"))):
                collect(child, f"{path}.cards[{i}]")

    for card, path in roots:
        collect(card, path)
    reject_malformed_list_fields(fields, tuple(fields), context, source=source)


@no_component_only
def reject_malformed_card_lists(
    config: Any, url_path: str, *, source: _Source = "config"
) -> None:
    """Without the component no frontend judges a saved dashboard's cards, so
    this route checks, as it always has, the ``cards`` of core stack cards
    before the save (issue #2548)."""
    views = config.get("views") if isinstance(config, dict) else None
    roots = (
        root
        for v, view in enumerate(_items(views))
        for root in _view_cards(view, f"views[{v}]")
    )
    _reject_stack_card_lists(roots, {"url_path": url_path}, source)


@no_component_only
def reject_malformed_patch_card_lists(
    patch: list[dict[str, Any]], url_path: str
) -> None:
    """The same check for the cards a patch's add/replace values hold,
    before the patch is applied."""
    _reject_stack_card_lists(
        _patch_value_cards(patch), {"url_path": url_path, "action": "patch"}, "patch"
    )


@no_component_only
def patch_writes_inside_card(patch: list[dict[str, Any]]) -> bool:
    """Whether an add/replace inside a card could carry a list field.

    Such ops need the stored config: only the parent card's type says whether
    ``cards`` there is a core list. Scalar edits (an icon, a name) never do.
    """
    return any(
        isinstance(op, dict)
        and op.get("op") in ("add", "replace")
        and _PATCH_INSIDE_CARD_PATH.fullmatch(path := str(op.get("path", "")))
        and (
            isinstance(op.get("value"), (dict, list))
            or path.rsplit("/", 1)[-1] == "cards"
        )
        for op in patch
    )
