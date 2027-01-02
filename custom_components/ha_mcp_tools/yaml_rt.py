"""ruamel.yaml round-trip helpers preserving comments and HA custom tags."""

from __future__ import annotations

import math
import os
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import date, datetime
from io import StringIO
from typing import Any

from annotatedyaml import SECRET_YAML
from annotatedyaml.loader import FastSafeLoader

from .bundled_server import prepare_component

# Core must still be able to import the integration to show its Repairs card.
BUNDLE_ERROR: ImportError | None = None
try:
    prepare_component()
    from custom_components.ha_mcp_tools._bundled.ruamel import yaml as ruamel_yaml
    from custom_components.ha_mcp_tools._bundled.ruamel.yaml.comments import (
        CommentedMap,
        CommentedSeq,
    )
    from custom_components.ha_mcp_tools._bundled.ruamel.yaml.error import CommentMark
    from custom_components.ha_mcp_tools._bundled.ruamel.yaml.scalarbool import (
        ScalarBoolean,
    )
    from custom_components.ha_mcp_tools._bundled.ruamel.yaml.scalarstring import (
        FoldedScalarString,
        LiteralScalarString,
    )
    from custom_components.ha_mcp_tools._bundled.ruamel.yaml.tokens import CommentToken
except ImportError as err:
    BUNDLE_ERROR = err
except SyntaxError as err:
    BUNDLE_ERROR = ImportError(f"Could not import the bundled YAML library: {err}")
    BUNDLE_ERROR.__cause__ = err


class _TaggedScalar:
    """Wrapper that stores a YAML tag + scalar value for lossless round-trip."""

    __slots__ = ("tag", "value")

    def __init__(self, tag: str, value: str) -> None:
        self.tag = tag
        self.value = value

    def __repr__(self) -> str:
        return f"_TaggedScalar({self.tag!r}, {self.value!r})"

    def __str__(self) -> str:
        return self.value

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, _TaggedScalar):
            return NotImplemented
        return self.tag == other.tag and self.value == other.value

    def __hash__(self) -> int:
        return hash((self.tag, self.value))


_HA_TAGS = tuple(
    sorted(
        tag
        for tag in FastSafeLoader.yaml_constructors
        if isinstance(tag, str) and tag.startswith("!")
    )
)


def _make_tag_constructor(tag: str) -> Callable[[Any, Any], _TaggedScalar]:
    """Return a ruamel.yaml constructor function for *tag*."""

    def _construct(loader: Any, node: Any) -> _TaggedScalar:
        return _TaggedScalar(tag, loader.construct_scalar(node))

    return _construct


def _represent_tagged_scalar(dumper: Any, data: _TaggedScalar) -> Any:
    """Representer that emits the original tag + scalar value."""
    return dumper.represent_scalar(data.tag, data.value)


def _register_ha_tags() -> None:
    """Register HA tag constructors/representers on the shared class registries.

    ``add_constructor`` / ``add_representer`` mutate class-level registries
    shared by all ``YAML(typ="rt")`` instances.  We call this once at import
    time; ``make_yaml()`` then only creates a fresh (thread-safe) instance.
    """
    # Use a temporary instance to access the Constructor/Representer classes
    _tmp = ruamel_yaml.YAML(typ="rt")
    for tag in _HA_TAGS:
        _tmp.Constructor.add_constructor(tag, _make_tag_constructor(tag))
    _tmp.Representer.add_representer(_TaggedScalar, _represent_tagged_scalar)


if BUNDLE_ERROR is None:
    _register_ha_tags()


# Effectively-infinite emitter line width. ruamel's default (~80 columns)
# re-wraps long lines on dump; inside a ``>`` folded scalar a new wrap
# adjacent to a more-indented line becomes a LITERAL newline on re-parse,
# silently corrupting string literals in blocks an edit never touched
# (#1720). Never introducing new wraps also keeps untouched long lines
# byte-stable across edits.
_NEVER_WRAP_WIDTH = 2**31


# A top-level mapping key: starts at column 0, `key:` with nothing (or a
# comment) after the colon. Quoted/exotic keys never match — detection
# then just falls back to the default style, which is safe.
_TOP_LEVEL_KEY_RE = re.compile(r"^[A-Za-z0-9_][^\s:]*:\s*(?:#.*)?$")
_DASH_RE = re.compile(r"^( *)- ")

# ruamel's compact defaults for block sequences (dash at the parent
# column). Used to RESET the shared per-thread instance between dumps.
_DEFAULT_SEQ_STYLE = (2, 0)


def detect_seq_indent(text: str) -> tuple[int, int] | None:
    """Detect the file's top-level block-sequence style.

    Returns ``(sequence, offset)`` for ``YAML.indent()`` — derived from
    the first list item that directly follows a top-level key — or
    ``None`` when the file has no such sequence. Only top-level
    sequences discriminate: nested dashes are indented in BOTH styles.
    """
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not _TOP_LEVEL_KEY_RE.match(line):
            continue
        for nxt in lines[i + 1 :]:
            if not nxt.strip() or nxt.lstrip().startswith("#"):
                continue
            m = _DASH_RE.match(nxt)
            if m:
                offset = len(m.group(1))
                return (offset + 2, offset)
            break  # value is not a sequence — try the next top-level key
    return None


def apply_seq_indent(ry: ruamel_yaml.YAML, style: tuple[int, int] | None) -> None:
    """Apply a detected sequence style (or the compact default) to *ry*.

    ``make_yaml()`` instances are cached per-thread, so the style MUST be
    (re)applied before every dump — passing ``None`` resets to the
    default instead of leaking the previous file's style.
    """
    sequence, offset = style if style is not None else _DEFAULT_SEQ_STYLE
    ry.indent(mapping=2, sequence=sequence, offset=offset)


def _build_yaml() -> ruamel_yaml.YAML:
    """Create a fresh round-trip YAML instance with HA tag support."""
    ry = ruamel_yaml.YAML(typ="rt")
    ry.preserve_quotes = True
    ry.width = _NEVER_WRAP_WIDTH
    return ry


class _YAMLStorage(threading.local):
    """Thread-local storage for ruamel.yaml instances."""

    yaml: ruamel_yaml.YAML


_STORAGE = _YAMLStorage()


def make_yaml() -> ruamel_yaml.YAML:
    """Return a round-trip YAML instance with HA tag support.

    The instance is cached per-thread to prevent ruamel.yaml from performing
    expensive plugin discovery (glob/scandir) on every call, which
    causes CPU spikes and event loop blocking during bulk edits.

    Thread-local storage is used because ruamel.yaml instances are not
    thread-safe.
    """
    if BUNDLE_ERROR is not None:
        raise BUNDLE_ERROR
    try:
        return _STORAGE.yaml
    except AttributeError:
        _STORAGE.yaml = _build_yaml()
        return _STORAGE.yaml


def yaml_dumps(ry: ruamel_yaml.YAML, data: Any) -> str:
    """Dump *data* to a string using the given YAML instance."""
    buf = StringIO()
    ry.dump(data, buf)
    return buf.getvalue()


def _token_lines(tokens: list[CommentToken] | None) -> list[str]:
    text = "".join(" " * t.start_mark.column + t.value for t in tokens or [])
    return text.removesuffix("\n").split("\n") if text else []


class _Ending:
    """The comment lines that end the value of a key, where ruamel keeps them."""

    def __init__(self, data: Any, key: str, start: int = 0) -> None:
        self._slot: list[Any] = [None]
        self._index = 0
        self._list: Any = None
        node: Any = data
        last: Any = key
        while isinstance(node, (CommentedMap, CommentedSeq)) and node:
            # A mapping keeps the comment after a value in slot 2, a list in slot 0.
            index = 0 if isinstance(node, CommentedSeq) else 2
            slot = node.ca.items.get(last)
            # An alias shares the comment below its anchor, further up in the file.
            if slot and slot[index] and slot[index].start_mark.line >= start:
                self._slot, self._index = slot, index
            node = node[last]
            if isinstance(node, CommentedMap) and node:
                own = [k for k in node if k in (node.lc.data or node)]
                if not own:  # Only merged keys are left, which are kept elsewhere.
                    break
                last = own[-1]
            elif isinstance(node, CommentedSeq) and node:
                last = len(node) - 1
                # After a last value in flow style, a list keeps them instead.
                if node.ca.end and node.ca.end[0].start_mark.line >= start:
                    self._list = node.ca
        token = self._slot[self._index]
        self.lines = _token_lines(self._list.end if self._list else token and [token])
        # A token starts with the rest of the value's line, except after a block scalar.
        block_scalar = isinstance(node, (FoldedScalarString, LiteralScalarString))
        self.own = 0 if self._list or block_scalar else 1

    def keep(self, count: int) -> None:
        """Leave only the first ``count`` lines there."""
        kept = "".join(f"{line}\n" for line in self.lines[:count])
        if kept:
            token = self._list.end[0] if self._list else self._slot[self._index]
            token.value = kept[token.start_mark.column :]
        if self._list:
            self._list.end = self._list.end[:1] if kept else []
        elif not kept:
            self._slot[self._index] = None


def _comments(lines: list[str]) -> list[str]:
    return [line.rstrip() for line in lines if line.strip()]


def _cut_lines_below(data: CommentedMap, key: str) -> list[str]:
    """Take the lines from the first comment at the column of ``key`` on, with the
    blank lines above it, out of the end of its value."""
    line, column = data.lc.key(key)
    ending = _Ending(data, key, line)
    cut = None
    for i, text in enumerate(ending.lines[ending.own :], ending.own):
        if not text.strip():
            cut = i if cut is None else cut
        elif len(text) - len(text.lstrip()) <= column:
            ending.keep(cut := i if cut is None else cut)
            return ending.lines[cut:]
        else:  # A comment further in belongs to the value.
            cut = None
    return []


@contextmanager
def keep_comments_below(
    data: Any, path: tuple[str, ...], adding: bool = False
) -> Iterator[None]:
    """Edit the value at ``path`` and keep the comment lines below it.

    ruamel keeps the lines above a key, and those that end a file, at the end
    of the value before them. There they would go with a value that is replaced
    or deleted, and an addition would land below them. A replacement read from
    the file ends with them already, items that are ``adding`` to it never do.
    """
    taken = []
    node = data
    for key in path:
        if not isinstance(node, CommentedMap) or key not in (node.lc.data or ()):
            break
        lines = _cut_lines_below(node, key)
        later = list(node)[list(node).index(key) + 1 :]
        following = next((k for k in later if k in node.lc.data), None)
        # Below an empty or flow value, ruamel keeps them at the key they are above.
        above = _token_lines((node.ca.items.get(key) or [None, None])[1])
        taken.append((node, key, following, above, lines))
        node = node[key]
    yield
    below: list[str] = []
    while taken:
        node, key, following, above, lines = taken.pop()
        lines = below + lines
        if key not in node:
            while lines and not above and not lines[0].strip():
                del lines[0]
            lines = above + lines
        # A mapping emptied by the edit is gone, its lines go below its own key.
        below = lines if taken and taken[-1][0].get(taken[-1][1]) is not node else []
        if below or not lines:
            continue
        if key in node and not adding:
            comments, ending = _comments(lines), _comments(_Ending(node, key).lines)
            if ending[-len(comments) :] == comments:
                continue
        block = [
            CommentToken(f"{text}\n", CommentMark(len(line) - len(text)))
            for line in lines
            for text in [line.lstrip()]
        ]
        if following is None:
            node.ca.comment = node.ca.comment or [None, None]
            node.ca.end = [*block, *node.ca.end]
        else:
            before = node.ca.items.setdefault(following, [None, [], None, None])
            before[1] = [*block, *(before[1] or [])]


def add_items(parent: Any, key: str, addition: Any) -> None:
    """Add the items of ``addition`` to the value of ``key``, with the comments of
    both, which a plain ``+`` or ``update`` does not keep."""
    existing = parent[key]
    if isinstance(existing, CommentedSeq):
        result = parent[key] = CommentedSeq([*existing, *addition])
        # An alias repeats the items of its anchor, not the comments there.
        own = (parent.lc.data or {}).get(key)
        if own and existing.lc.line >= own[0]:
            existing.copy_attributes(result, memo={})
        result.fa.set_block_style()
        new = {i: len(existing) + i for i in range(len(addition))}
    else:
        result = existing
        new = {name: name for name in addition if name not in existing}
        for name, value in addition.items():
            with keep_comments_below(existing, (name,)):
                existing[name] = value
    above = addition.ca.comment and addition.ca.comment[1]
    for i, (source, added) in enumerate(new.items()):
        slot = addition.ca.items.get(source) or [None] * 4
        if above and i == 0:
            slot[1] = above
        result.ca.items[added] = slot
    if new and addition.ca.end:
        result.ca.comment = result.ca.comment or [None, None]
        result.ca.end = [*result.ca.end, *addition.ca.end]


def _jsonify_float(node: float) -> float | str:
    """Narrow a float to something json can encode.

    ``.inf``/``.nan`` are valid YAML with no JSON encoding, so they render back
    to their YAML source form — the same treatment a tag gets.
    """
    if math.isnan(node):
        return ".nan"
    if math.isinf(node):
        return ".inf" if node > 0 else "-.inf"
    return float(node)


def yaml_jsonify(node: Any) -> Any:
    """Convert a round-trip node into JSON-serializable plain Python.

    An HA tag is rendered back to its SOURCE form (``!secret api_key``), never
    resolved: the value behind a ``!secret`` lives in secrets.yaml and is not
    looked up here, so a parsed view carries no plaintext-secret surface — the
    same property the round-trip text view has. Lives here because this module
    owns ``_TaggedScalar`` and the tag registry.

    ruamel's scalar types subclass the builtins (``ScalarInt``/``ScalarFloat``/
    ``ScalarString``), so they are narrowed to the plain type; timestamps
    (``!!timestamp``) come back as ``date``/``datetime``, which json cannot
    encode, and become ISO strings. Non-finite floats (``.inf``/``.nan``) have
    no JSON encoding either, so they render back to their YAML source form —
    the same treatment a tag gets.
    """
    if isinstance(node, _TaggedScalar):
        return f"{node.tag} {node.value}".strip()
    if isinstance(node, dict):
        return {str(key): yaml_jsonify(value) for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [yaml_jsonify(item) for item in node]
    # Both branches must precede int: plain bool subclasses int, and a bool
    # carrying an anchor loads as ruamel's ScalarBoolean, which subclasses int
    # WITHOUT subclassing bool — so an `enabled: &flag true` would otherwise
    # serialize as 1.
    if node is None or isinstance(node, bool):
        return node
    if isinstance(node, ScalarBoolean):
        return bool(node)
    if isinstance(node, int):
        return int(node)
    if isinstance(node, float):
        return _jsonify_float(node)
    if isinstance(node, str):
        return str(node)
    if isinstance(node, (datetime, date)):
        return node.isoformat()
    return str(node)


def _key_file(node: dict, name: str) -> str | None:
    """Read the origin of the actual key object kept by Core's YAML loader."""
    if name not in node:
        return None
    key = next(key for key in node if key == name)
    return getattr(key, "__config_file__", getattr(node, "__config_file__", None))


def _walk_yaml_mappings(
    node: Any,
    parts: list[str],
    seen: set[int],
    found: set[str],
    parent_file: str | None = None,
) -> None:
    """Collect the file that writes ``parts[0]`` wherever the whole path is in
    Core's config, also below an include tag. Only a key at the top of a file
    counts: ``sensor`` under ``template`` is not a definition of ``sensor``.
    The rest of the path may be merged in from other files; the caller reads
    the file and says so when the path is not readable there."""
    if id(node) in seen:
        return
    seen.add(id(node))
    node_file = getattr(node, "__config_file__", parent_file)
    if isinstance(node, list):
        for child in node:
            _walk_yaml_mappings(child, parts, seen, found, node_file)
    elif isinstance(node, dict):
        # !include and !include_dir_merge_named credit the resulting mapping
        # to the including file, but each written key retains its own origin.
        root_file = _key_file(node, parts[0])
        if (
            root_file
            and root_file != parent_file
            and os.path.basename(root_file) != SECRET_YAML
        ):
            current = node[parts[0]]
            for part in parts[1:]:
                if not isinstance(current, dict) or part not in current:
                    break
                current = current[part]
            else:
                found.add(root_file)
        for key, child in node.items():
            if isinstance(child, (dict, list)):
                _walk_yaml_mappings(
                    child,
                    parts,
                    seen,
                    found,
                    getattr(key, "__config_file__", node_file),
                )


def find_yaml_key_files(config: Any, yaml_path: str) -> list[str]:
    """Return files whose mappings define ``yaml_path`` in Core's loaded config.

    Core's ``annotatedyaml`` loader tags every mapping it loads with
    ``__config_file__``. Walking the merged config finds keys in packages and
    included folders that a one-level glob cannot see. Values are never
    returned; only the source file names leave this function.
    """
    parts = yaml_path.split(".")
    if not all(parts):
        return []
    found: set[str] = set()
    _walk_yaml_mappings(config, parts, set(), found)
    return sorted(found)
