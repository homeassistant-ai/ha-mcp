"""Home Assistant's own Lovelace card definitions, read from the frontend on disk (issue #2632).

Core stores dashboard config unchecked; the only definition of a card lives in
the frontend Core serves (the ``hass_frontend`` package). Each card editor
there carries the form the UI renders (an ha-form schema) and the struct its
``setConfig`` asserts. Both are JavaScript expressions in the built files,
which ``frontend_build`` evaluates; dashboard configs reach the engine as JSON
data.
"""

from __future__ import annotations

import asyncio
import bisect
import json
import logging
import re
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from homeassistant.exceptions import HomeAssistantError

from .card_page import CardCheck, CardToCheck
from .card_runtime import async_ensure_runtime
from .custom_cards import (
    CustomCards,
    PageCheck,
    async_get_custom_cards,
    custom_load_status,
)
from .frontend_build import (
    _MODULE_ID,
    FrontendBuild,
    _aliases,
    _balanced_end,
    _local_definition,
    _module_id,
)
from .search_page import FrontendSearch

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The element registration, ``(0,x.EM)("hui-tile-card")`` or ``x.EM("hui-tile-card")``;
# never a createElement.
_TAG_RE = re.compile(
    r"(?:\)|(?<![\w$.])[\w$]+\.(?!createElement\b)[\w$]+)"
    r'\("(hui-[a-z0-9-]+-card(?:-editor)?)"\)'
)
_EDITOR_REF_RE = re.compile(r'"(hui-[a-z0-9-]+-card-editor)"')
# The editor asserts its struct on the raw config; an editor that migrates the
# config first is skipped, since the raw config would draw false warnings.
_STRUCT_RE = re.compile(
    r"setConfig\(([\w$]+)\)\{[^}]*?\(0,[\w$]+\.[\w$]+\)\(([\w$.]+),([\w$]+)\)"
)
_SCHEMA_FN_RE = re.compile(r"_schema=\(0,[\w$]+\.[\w$]+\)\(")
_I18N = "ui.panel.lovelace.editor.card."
_MAX_WARNINGS = 20
# Leave room for save/readback and transport within the 30-second command wait.
CARD_WORK_SECONDS = 20.0
# How long a save or describe waits for the custom-card refresh.
CUSTOM_WAIT_SECONDS = 5.0
# How long a save checks cards on the dashboard page.
CARD_CHECK_SECONDS = 5.0
# What a card throws because the page is not a browser (a missing API) says
# nothing about its config, and a TypeError can be either: these are reported
# as inconclusive. A runaway card the time limit cuts off never gets here:
# QuickJS interrupts are uncatchable, and that card does not answer.
_SANDBOX_ERRORS = frozenset(
    {"ReferenceError", "RangeError", "SyntaxError", "InternalError"}
)
_INCONCLUSIVE_ERRORS = _SANDBOX_ERRORS | {"TypeError"}
_NOT_CHECKED = "Cards were not checked: "
_STARTING = _NOT_CHECKED + "card checking is still starting; try the save again"


def _stored_fields(
    fields: list[Any], types: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Use raw-config struct metadata where editor fields need translation."""
    result = []
    primitive = {"boolean": "boolean", "number": "number", "string": "text"}
    for original in fields:
        if not isinstance(original, dict):
            continue
        field = dict(original)
        name = field.get("name")
        children = field.get("schema")
        layout = isinstance(children, list) and (not name or field.get("flatten"))
        if types is not None and name and not layout and name not in types:
            continue  # Editor-only values are not accepted in stored config.
        expected = (types or {}).get(name, {}) if isinstance(name, str) else {}
        if isinstance(children, list):
            field["schema"] = _stored_fields(
                children, types if layout else expected.get("schema")
            )
        else:
            selector = field.get("selector", {})
            kind = next(iter(selector), None) if isinstance(selector, dict) else None
            stored_kind = primitive.get(expected.get("type", ""))
            if kind in primitive.values() and stored_kind and kind != stored_kind:
                field["selector"] = {stored_kind: {}}
                field.pop("default", None)  # The editor default has the old type.
        result.append(field)
    return result


def _complete_fields(
    fields: list[dict[str, Any]], types: dict[str, Any] | None
) -> list[dict[str, Any]]:
    """Include struct fields configured outside the editor's ha-form."""
    names = _field_names(fields)
    return [
        *fields,
        *(
            {"name": name, "type": metadata["type"]}
            for name, metadata in (types or {}).items()
            if name != "type" and name not in names
        ),
    ]


def _field_names(fields: list[dict[str, Any]]) -> set[str]:
    names = set()
    for field in fields:
        children = field.get("schema")
        if isinstance(children, list) and (
            not field.get("name") or field.get("flatten")
        ):
            names.update(_field_names(children))
        elif field.get("name"):
            names.add(field["name"])
    return names


class CardDefinitions(FrontendBuild):
    """Card types, forms and validators from one installed frontend build."""

    def __init__(self, root: Path) -> None:
        self._tag_module: dict[str, str] = {}  # element tag -> module id
        self._card_types: set[str] = set()
        self._struct_keys: dict[str, list[str] | None] = {}
        super().__init__(root)
        self.search = FrontendSearch(self)
        for tag in self._tag_module:
            if not tag.endswith("-card-editor"):
                self._card_types.add(tag[len("hui-") : -len("-card")])
        if not {"entities", "tile"} <= self._card_types:
            raise ValueError("Frontend card index is incomplete")
        self._strings = _load_strings(root)
        # Dialogs also register hui-*-card tags. Real cards have an editor
        # name or implement (possibly inherit) the card setConfig contract.
        self._card_types = {tag for tag in self._card_types if self._is_card(tag)}

    def _is_card(self, card_type: str) -> bool:
        if f"{_I18N}{card_type}.name" in self._strings:
            return True
        pending = [self._body(f"hui-{card_type}-card")]
        seen: set[str] = set()
        # Unnamed aliases, e.g. shopping-list, inherit an imported card class.
        # Inspect its source without instantiating browser elements.
        while pending and len(seen) < 20:
            body = pending.pop()
            if re.search(r"setConfig\([\w$]+\)\{", body):
                return True
            aliases = _aliases(body)
            for alias in re.findall(r"\bextends ([\w$]+)\.[\w$]+", body):
                module_id = aliases.get(alias)
                if module_id is not None and module_id not in seen:
                    seen.add(module_id)
                    pending.append(
                        self._js("source", {"id": module_id}).get("value", "")
                    )
        return False

    def _index_file(self, text: str, starts: list[tuple[int, str]]) -> None:
        for m in _TAG_RE.finditer(text):
            owner = bisect.bisect_left(starts, (m.start(), "")) - 1
            if owner >= 0:
                self._tag_module.setdefault(m.group(1), starts[owner][1])

    def _body(self, tag: str) -> str:
        """A module's source as the engine parsed it (exact, unlike a scan)."""
        module_id = self._tag_module.get(tag)
        if module_id is None:
            return ""
        return self._module_body(module_id)

    def _editor_body(self, card_type: str) -> str:
        body = self._body(self._editor(card_type))
        if body:
            return body
        card = self._body(f"hui-{card_type}-card")
        form = re.search(r"getConfigForm\(\)\{", card)
        if form:
            end = _balanced_end(card, form.end() - 1)
            module = re.search(
                rf"\.bind\([\w$]+,({_MODULE_ID})\)", card[form.end() : end]
            )
            if module:
                return self._module_body(_module_id(module.group(1)))
        return ""

    def _editor(self, card_type: str) -> str:
        """The editor tag the card's ``getConfigElement`` creates."""
        tag = f"hui-{card_type}-card-editor"
        if tag in self._tag_module:
            return tag
        ref = _EDITOR_REF_RE.search(self._body(f"hui-{card_type}-card"))
        return ref.group(1) if ref else ""

    def card_types(self) -> list[dict[str, Any]]:
        listed = []
        for card_type in sorted(self._card_types):
            name = self._strings.get(f"{_I18N}{card_type}.name")
            if name is None:
                continue
            listed.append(
                {
                    "type": card_type,
                    "name": name,
                    "description": self._strings.get(f"{_I18N}{card_type}.description"),
                }
            )
        return listed

    def describe(self, card_type: str) -> dict[str, Any] | None:
        if card_type not in self._card_types:
            return None
        result: dict[str, Any] = {
            "type": card_type,
            "name": self._strings.get(f"{_I18N}{card_type}.name"),
            "description": self._strings.get(f"{_I18N}{card_type}.description"),
            "fields": None,
            "field_coverage": "partial",
            "note": "Fields come from the installed frontend's editor form and struct. "
            "Runtime cards may support additional options; an omitted field does not mean it is invalid.",
        }
        body = self._editor_body(card_type)
        types = (
            self._js("field_types", {"key": card_type}).get("value")
            if self._struct_ready(card_type)
            else None
        )
        fields = None
        if types is None:
            result["field_coverage"] = "unfiltered"
            result["note"] = (
                "The stored-config schema could not be evaluated. These are unfiltered editor fields, which may include UI-only values or omit stored options; they are not a validation contract."
            )
        for expr in _schema_expressions(body):
            try:
                value = self._evaluate("schema", body, expr)
            except ValueError:
                continue
            if isinstance(value, list):
                fields = _stored_fields(value, types)
                break
        if fields is not None or types:
            result["fields"] = self._with_help(
                card_type, _complete_fields(fields or [], types)
            )
        if result["fields"] is None:
            result.pop("field_coverage")
            result.pop("note")
        return result

    def _with_help(self, card_type: str, fields: list[Any]) -> list[Any]:
        for field in fields:
            if not isinstance(field, dict):
                continue
            name = field.get("name")
            if name and "description" not in field:
                help_text = self._strings.get(
                    f"{_I18N}{card_type}.{name}_helper"
                ) or self._strings.get(f"{_I18N}generic.{name}_helper")
                if help_text:
                    field["description"] = help_text
            if isinstance(field.get("schema"), list):
                self._with_help(card_type, field["schema"])
        return fields

    def _struct_ready(self, card_type: str) -> bool:
        if card_type not in self._struct_keys:
            body = self._editor_body(card_type)
            match = _STRUCT_RE.search(body)
            form_match = re.search(
                r"assertConfig:([\w$]+)=>\(0,[\w$]+\.[\w$]+\)\(([\w$]+),([\w$]+)\)",
                body,
            )
            match = match or form_match
            definition = (
                _local_definition(body, match.group(3))
                if match and match.group(1) == match.group(2)
                else None
            )
            keys = None
            if definition:
                try:
                    keys = self._evaluate("struct", body, definition, key=card_type)
                except ValueError as exc:
                    _LOGGER.debug(
                        "Card validator %s is unavailable: %s", card_type, exc
                    )
            self._struct_keys[card_type] = keys
        return self._struct_keys[card_type] is not None

    def validate(
        self,
        config: dict[str, Any],
        custom: CustomCards | None = None,
        *,
        unavailable: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        deadline: float | None = None,
        states: dict[str, Any] | None = None,
    ) -> list[str]:
        """What the frontend shows for each card: its error card and its visual
        editor's warnings and errors; then inconclusive notices; then the cards
        that were not checked: without ``custom`` (``unavailable`` says why),
        on a resource that did not load, not answering, or past the time budget
        (by ``clock``). A save that waited past ``deadline`` for the page
        checks no card. ``states``: the state objects the frontend's
        ``hass.states`` holds for the card editors (``config_states``)."""
        partial_paths: set[str] = set()
        positions = [
            (path, CardToCheck(card, path in partial_paths))
            for path, card in _cards(config, partial_paths)
            if path not in partial_paths or _type_written(card)
        ]
        warnings: list[str] = []
        not_checked: list[str] = []
        if not positions:
            pass
        elif custom is None:
            not_checked.append(unavailable or _unavailable(None))
        else:
            report = _page_report(
                self, custom, config, positions, clock, deadline, states
            )
            if report is None:
                not_checked.append(
                    _unavailable("the dashboard page could not run them")
                )
            else:
                warnings = report.found
                # Inconclusive checks and unanswered editors are coverage too.
                not_checked = [*report.notices(), *report.not_checked()]
        if len(warnings) > _MAX_WARNINGS:
            more = len(warnings) - _MAX_WARNINGS
            noun = "diagnostic" if more == 1 else "diagnostics"
            warnings = [*warnings[:_MAX_WARNINGS], f"...and {more} more card {noun}"]
        # Coverage is independent of the diagnostic cap: never hide what was
        # not checked.
        return [*warnings, *not_checked]


def _type_written(card: dict[str, Any]) -> bool:
    """A custom card's child whose type is written out, not left to the
    parent's templates: the frontend looks that type up."""
    card_type = card.get("type")
    return (
        isinstance(card_type, str) and "${" not in card_type and "[[[" not in card_type
    )


def _unavailable(reason: str | None) -> str:
    detail = f" ({reason})" if reason else ""
    return f"{_NOT_CHECKED}card checking is unavailable{detail}"


class _Group:
    """Cards that share one notice: how many, and the first one's path."""

    def __init__(self) -> None:
        self.first: dict[Any, str] = {}
        self.count: dict[Any, int] = {}

    def add(self, key: Any, path: str) -> None:
        self.first.setdefault(key, path)
        self.count[key] = self.count.get(key, 0) + 1

    def where(self, key: Any, card_type: str) -> str:
        path, count = self.first[key], self.count[key]
        if count == 1:
            return f"{path} ({card_type})"
        return f"{card_type} ({count} cards; first at {path})"


def _page_report(
    build: FrontendBuild,
    custom: CustomCards,
    config: dict[str, Any],
    positions: list[tuple[str, CardToCheck]],
    clock: Callable[[], float],
    deadline: float | None,
    states: dict[str, Any] | None,
) -> _PageReport | None:
    """The page's answer for each card, or ``None`` when the page could not
    check them (``deadline``: ``CustomCards.check_cards``)."""
    try:
        page: PageCheck = custom.check_cards(
            build,
            config,
            [card for _, card in positions],
            CARD_CHECK_SECONDS,
            clock,
            deadline,
            states,
        )
    except Exception:
        _LOGGER.debug("The dashboard page could not check cards", exc_info=True)
        return None
    report = _PageReport(page)
    for (path, (card, _)), result in zip(positions, page.cards, strict=True):
        report.add(path, card, result)
    return report


class _PageReport:
    """The page's answers turned into what the frontend reports for each card
    (its error card, its editor's errors and warnings under the frontend's
    headings), grouped notices, and the cards that were not checked."""

    def __init__(self, page: PageCheck) -> None:
        self._page = page
        self.found: list[str] = []
        self.unchecked = 0
        self._inconclusive = _Group()
        self._editorless = _Group()
        self._unloaded = _Group()
        self._unanswered = _Group()

    def add(self, path: str, card: dict[str, Any], result: CardCheck) -> None:
        card_type = str(card.get("type"))
        if result.state == "unchecked":
            self.unchecked += 1
            return
        if result.state == "unanswered":
            self._unanswered.add(None, path)
            return
        where = f"{path} ({card_type})" if isinstance(card.get("type"), str) else path
        error = result.error
        if error is None:
            pass
        elif error.defined is False and self._page.not_loaded:
            # A resource that did not load may define it.
            self._unloaded.add(None, path)
        elif error.exception in _INCONCLUSIVE_ERRORS:
            self._inconclusive.add((card_type, error.exception, error.message), path)
        else:
            self.found.append(f"{where}: {error.message}")
        editor = result.editor
        if editor is not None and editor.exception is not None:
            name, message = editor.exception
            if name in _INCONCLUSIVE_ERRORS:
                # The editor needs what the page lacks; its messages are no
                # verdict on the config.
                self._inconclusive.add((card_type, name, message), path)
                editor = None
        if editor is not None:
            headings = self._page.headings
            self.found.extend(
                f"{where}: {headings['error']}: {m}" for m in editor.errors
            )
            self.found.extend(
                f"{where}: {headings['warning']}: {m}" for m in editor.warnings
            )
        if result.editor_unchecked is not None:
            self._editorless.add((card_type, result.editor_unchecked), path)

    def notices(self) -> list[str]:
        """Inconclusive checks and visual editors that were not checked."""
        inconclusive, editorless = self._inconclusive, self._editorless
        notices = [
            f"{inconclusive.where(key, key[0])}: configuration check inconclusive "
            f"({key[1]}: {key[2]}); this may reflect an unavailable browser API, "
            "so it does not establish invalid configuration"
            for key in inconclusive.first
        ]
        notices.extend(
            f"{editorless.where(key, key[0])}: the card's visual editor "
            f"was not checked: {key[1]}"
            for key in editorless.first
        )
        return notices

    def not_checked(self) -> list[str]:
        """The cards that were not checked, and why."""
        lines = []
        if self._unloaded.first:
            resources = "; ".join(
                f"{r} ({why})" for r, why in self._page.not_loaded.items()
            )
            count = self._unloaded.count[None]
            noun, it = ("custom card", "it") if count == 1 else ("custom cards", "them")
            lines.append(
                f"{count} {noun} not checked (first at {self._unloaded.first[None]}): "
                "these resources did not load on the dashboard page and may define "
                f"{it}: {resources}"
            )
        if self._unanswered.first:
            count = self._unanswered.count[None]
            noun, pronoun = ("card", "it") if count == 1 else ("cards", "they")
            lines.append(
                f"{count} {noun} not checked: {pronoun} did not answer in the "
                f"dashboard page (first at {self._unanswered.first[None]})"
            )
        if self.unchecked:
            noun = "card" if self.unchecked == 1 else "cards"
            lines.append(f"{self.unchecked} {noun} not checked (time budget)")
        return lines


def _schema_expressions(body: str) -> list[str]:
    """The editor's form: a memoized ``_schema`` function, a module constant,
    or else the first inline ``schema`` list (a form object's, or the fields
    of a layout group wrapping the whole form)."""
    found = []
    for m in _SCHEMA_FN_RE.finditer(body):
        end = _balanced_end(body, m.end() - 1)
        if end > 0:
            found.append(body[m.end() : end - 1])
    for m in re.finditer(
        r"\.schema=\$\{([\w$]+)\}|(?<=[{,])schema:([\w$]+)(?=[,}])", body
    ):
        definition = _local_definition(body, m.group(1) or m.group(2))
        if definition and definition.startswith("["):
            found.append(definition)
    inline = re.search(r"(?<=[{,])schema:(?=\[)", body)
    if not found and inline:
        found.append(body[inline.end() : _balanced_end(body, inline.end())])
    return found


def _load_strings(root: Path) -> dict[str, str]:
    """The English lovelace strings (card names, descriptions, field help)."""
    for path in (root / "static" / "translations" / "lovelace").glob("en-*.json"):
        if re.fullmatch(r"en-[0-9a-f]+\.json", path.name):
            data = json.loads(path.read_text(encoding="utf-8"))
            return {k: v for k, v in data.items() if k.startswith(_I18N)}
    return {}


def _walk_card(
    path: str,
    card: Any,
    found: list[tuple[str, dict[str, Any]]],
    depth: int = 0,
    *,
    container: bool = False,
    partial: bool = False,
    type_only: set[str] | None = None,
) -> None:
    """Collect card positions by the search walk's discovery heuristic (common
    container keys, not a frontend contract). A custom card's children, which
    that card may fill in or template before the frontend sees them, go in
    ``type_only``: only their type is looked up."""
    if not isinstance(card, dict) or depth > 50:
        return
    if not container or "type" in card:
        found.append((path, card))
        if partial and type_only is not None:
            type_only.add(path)
    nested_partial = partial or str(card.get("type", "")).startswith("custom:")
    children = card.get("cards")
    for i, child in enumerate(children if isinstance(children, list) else []):
        _walk_card(
            f"{path}.cards[{i}]",
            child,
            found,
            depth + 1,
            partial=nested_partial,
            type_only=type_only,
        )
    # entity-filter's ``card`` is skipped: the parent fills in its
    # ``entities``, so the card as written is not what the frontend creates.
    if (
        card.get("type") == "conditional"
        or str(card.get("type", "")).startswith("custom:")
        or container
    ):
        _walk_card(
            f"{path}.card",
            card.get("card"),
            found,
            depth + 1,
            partial=nested_partial,
            type_only=type_only,
        )
    # Match the search walk's named containers; field wrappers are not cards.
    for key in ("custom_fields", "states"):
        named = card.get(key)
        if isinstance(named, dict):
            for name, child in named.items():
                if isinstance(name, str):
                    _walk_card(
                        f"{path}.{key}[{json.dumps(name)}]",
                        child,
                        found,
                        depth + 1,
                        container=key == "custom_fields",
                        partial=nested_partial,
                        type_only=type_only,
                    )


def _cards(
    config: dict[str, Any], type_only: set[str] | None = None
) -> list[tuple[str, dict[str, Any]]]:
    """Every card position the frontend renders, nested stacks included."""
    found: list[tuple[str, dict[str, Any]]] = []
    views = config.get("views")
    for v, view in enumerate(views if isinstance(views, list) else []):
        if not isinstance(view, dict):
            continue
        header = view.get("header")
        if isinstance(header, dict):
            _walk_card(
                f"views[{v}].header.card",
                header.get("card"),
                found,
                type_only=type_only,
            )
        cards = view.get("cards")
        for i, card in enumerate(cards if isinstance(cards, list) else []):
            _walk_card(f"views[{v}].cards[{i}]", card, found, type_only=type_only)
        sections = view.get("sections")
        for s, section in enumerate(sections if isinstance(sections, list) else []):
            cards = section.get("cards") if isinstance(section, dict) else None
            for i, card in enumerate(cards if isinstance(cards, list) else []):
                _walk_card(
                    f"views[{v}].sections[{s}].cards[{i}]",
                    card,
                    found,
                    type_only=type_only,
                )
    return found


_definitions: CardDefinitions | None = None
_build_task: asyncio.Task[CardDefinitions | None] | None = None
_build_failed_at: float | None = None
# How long a command waits for the frontend index that is being built.
INDEX_WAIT_SECONDS = 15
BUILD_RETRY_SECONDS = 600


def reset_card_definitions_state() -> None:
    """Clear the process cache between isolated component lifecycles."""
    global _definitions, _build_task, _build_failed_at
    _definitions = None
    _build_task = None
    _build_failed_at = None


def _build() -> CardDefinitions | None:
    try:
        import hass_frontend

        return CardDefinitions(hass_frontend.where())
    except Exception:
        _LOGGER.warning("Card definitions are unavailable", exc_info=True)
        return None


async def async_get_definitions(
    hass: HomeAssistant, timeout: float | None = None
) -> CardDefinitions | None:
    """Share the frontend index; retry failed initialization after a cooldown."""
    global _build_task, _definitions
    if _definitions is not None:
        return _definitions
    task = _build_task
    if (
        task is not None
        and task.done()
        and _build_failed_at is not None
        and time.monotonic() - _build_failed_at >= BUILD_RETRY_SECONDS
    ):
        task = None
    if task is None:

        async def _run() -> CardDefinitions | None:
            global _build_failed_at
            built: CardDefinitions | None = None
            if await async_ensure_runtime(hass):
                built = await hass.async_add_executor_job(_build)
            _build_failed_at = time.monotonic() if built is None else None
            return built

        task = _build_task = hass.async_create_background_task(
            _run(), "ha_mcp_tools card definitions"
        )
    try:
        _definitions = await asyncio.wait_for(asyncio.shield(task), timeout)
    except TimeoutError:
        return None
    return _definitions


async def async_frontend_build(
    hass: HomeAssistant, timeout: float = INDEX_WAIT_SECONDS
) -> CardDefinitions:
    """The shared frontend index for a command that runs the frontend's own
    code, or the command's error saying why there is none."""
    definitions = await async_get_definitions(hass, timeout=timeout)
    if definitions is not None:
        return definitions
    if _build_task is not None and _build_task.done():
        raise HomeAssistantError("The installed frontend's code could not be loaded")
    raise HomeAssistantError(
        "The installed frontend's code is still being indexed; ask again in a minute"
    )


def _starting(status: dict[str, Any]) -> bool:
    """The card index or the custom-card refresh is still being built."""
    building = _build_task is not None and not _build_task.done()
    return building or status["state"] == "loading"


def config_states(hass: HomeAssistant, config: Any) -> dict[str, Any]:
    """The state objects of the entities ``config`` names, as the frontend's
    ``hass.states`` holds them: a card editor reads its entity's there."""
    states: dict[str, Any] = {}
    pending = [config]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str) and (state := hass.states.get(value)):
            states[state.entity_id] = json.loads(state.as_dict_json)
    return states


async def async_card_warnings(hass: HomeAssistant, config: dict[str, Any]) -> list[str]:
    """Advisory warnings for a saved dashboard; never fails the write."""
    if not _cards(config):
        return []
    custom: CustomCards | None = None
    deadline = time.monotonic() + CARD_WORK_SECONDS
    try:
        async with asyncio.timeout(CARD_WORK_SECONDS):
            definitions = await async_get_definitions(hass, timeout=INDEX_WAIT_SECONDS)
            if definitions is None:
                status = custom_load_status(None)
                if _starting(status):
                    return [_STARTING]
                return [
                    _unavailable("the frontend's card definitions could not be read")
                ]
            custom = await async_get_custom_cards(hass, timeout=CUSTOM_WAIT_SECONDS)
            unavailable = None
            if custom is None:
                status = custom_load_status(None)
                unavailable = (
                    _STARTING
                    if _starting(status)
                    else _unavailable(status.get("reason"))
                )
            warnings: list[str] = await hass.async_add_executor_job(
                partial(
                    definitions.validate,
                    config,
                    custom,
                    unavailable=unavailable,
                    deadline=deadline,
                    states=config_states(hass, config),
                )
            )
            return warnings
    except TimeoutError:
        if _starting(custom_load_status(custom)):
            return [_STARTING]
        return [
            f"{_NOT_CHECKED}checking them took longer than {CARD_WORK_SECONDS:g} seconds"
        ]
    except Exception:
        _LOGGER.warning("Card validation failed", exc_info=True)
        return [_unavailable("the check failed; see the Home Assistant log")]
