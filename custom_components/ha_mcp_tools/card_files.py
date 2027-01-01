"""A custom card's file, with the files it imports.

A browser fetches what a module imports. QuickJS here has no module loader, so
the files a card is split into are joined into the one that is loaded, and one
it asks for later (``import()``, as for its visual editor) is loaded then. Not
joined, and then the card does not load: files that import each other, and of
``export const`` a destructured name or any but the first of several. A name
keeps the value it had when it was imported, also when its file changes it later.
"""

from __future__ import annotations

import json
import logging
import re
from abc import abstractmethod
from collections.abc import Iterable, Iterator
from functools import partial
from pathlib import Path

from .card_runtime import JsRuntime, compiled_size

_LOGGER = logging.getLogger(__name__)

# What the joined files need in the page; ``ran``, ``wanted`` and ``arrived`` are
# ops of the page's own source, as nothing may be compiled beside the cards.
FILES_JS = r"""
// What each file exports once it ran, and the promise of its one run.
var __files = {}, __runs = {};
function __run(file, body) {
  if (!__runs[file]) __runs[file] = body().then(function (o) { __files[file] = o; });
  return __runs[file];
}
var __wanted = [], __asked = {};
function __import(file) {
  if (!__asked[file]) {
    var asked = __asked[file] = {};
    asked.promise = new Promise(function (ok, no) { asked.ok = ok; asked.no = no; });
    __wanted.push(file);
  }
  return __asked[file].promise;
}
function __arrived(file, error) {
  if (error) __asked[file].no(error); else __asked[file].ok(__files[file]);
}
"""

_NAMES = r"\{(?P<names>[^{}]*)\}"
_SOURCE = r"""(?P<quote>["'])(?P<source>\.{1,2}/[^"'\n]+)(?P=quote)\s*;?"""
# An ``import``, or an ``export`` of what another file exports. ``\s*+`` gives
# nothing back, so a long run of spaces is read once.
_IMPORT = re.compile(
    r"(?<![\w$.])(?P<keyword>import|export)\s*+"
    rf"(?:(?:(?P<default>[\w$]++)\s*+,?\s*+)?"
    rf"(?:{_NAMES}|\*(?:\s*+as\s+(?P<all>[\w$]++))?)?"
    rf"\s*+from\s*+)?{_SOURCE}"
)
_IMPORT_LATER = re.compile(
    r"(?<![\w$.])import\s*+\(\s*+"
    r"""(?P<quote>["'`])(?P<source>\.{1,2}/[^"'`$\n]+)(?P=quote)\s*+\)"""
)
_EXPORT = re.compile(
    rf"(?<![\w$.])export(?:\s*+{_NAMES}\s*+;?|\s++(?P<default>default\b(?:\s++(?:(?="
    r"(?:async\s++)?(?:class|function)\b[\s*]*+(?!extends\b)(?P<named>[\w$]++))|"
    r"(?P<unnamed>class\b|(?:async\s++)?function\b\s*+\*?)))?)|"
    r"\s++(?=(?:async\s++)?(?:const|let|var|class|function)\b[\s*]*+"
    r"(?P<declared>[\w$]++)))"
)
_COMMENTS = r"//[^\n]*+|/\*(?:[^*]|\*(?!/))*+(?:\*/)?"
_COMMENT = re.compile(_COMMENTS)
# What ``_keywords`` goes by: a comment, a string or a regular expression is read
# over in one. A ``/`` starts the last where a value can stand.
_TOKEN = re.compile(
    rf"{_COMMENTS}|"
    r""""(?:[^"\\\n]|\\.)*+"?|'(?:[^'\\\n]|\\.)*+'?|"""
    r"(?:[(,=:\[!&|?;+\-*%~^<>]|\b(?:return|typeof|case|in|of|do|else|void)\b)\s*+"
    r"/(?![*/])(?:[^/\\\[\n]|\\.|\[(?:[^\]\\\n]|\\.)*+\])++/|"
    r"(?<![\w$.])(?P<keyword>import|export)(?![\w$])|[{}`]",
    re.DOTALL,
)
# The text of a template, up to its end or to a value in it.
_TEMPLATE = re.compile(r"(?:[^`\\$]|\\.|\$(?!\{))*+(?:`|(?P<value>\$\{))?", re.DOTALL)
_DEFAULT = "__default"


class SourceTooLarge(ValueError):
    """A card's files are larger than the limit."""


def mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def unchanged(files: dict[Path, float | None]) -> bool:
    """Whether every file still has the modification time it was read with."""
    return all(mtime(path) == read for path, read in files.items())


def _pairs(names: str) -> list[tuple[str, str]]:
    """``a as b, c``: each name and the one after ``as``."""
    parts = (part.split() for part in _COMMENT.sub("", names).split(","))
    return [(part[0], part[-1]) for part in parts if part]


def _throw(why: str) -> str:
    return f"throw new SyntaxError({json.dumps(why)});"


def _name(path: Path) -> str:
    return json.dumps(str(path))


def _loaded(path: Path) -> str:
    """Where the page keeps what the file ``path`` exports."""
    return f"__files[{_name(path)}]"


def _keywords(text: str) -> Iterator[int]:
    """Where each ``import`` and ``export`` of the code itself stands: not one in
    a comment, a string, a template or a regular expression."""
    end = depth = 0
    values: list[int] = []  # the depth of each template value being read
    while token := _TOKEN.search(text, end):
        end = token.end()
        if token["keyword"]:
            yield token.start()
        elif token[0] == "{":
            depth += 1
        elif token[0] == "`" or (token[0] == "}" and values and values[-1] == depth):
            if token[0] == "}":
                values.pop()
            if template := _TEMPLATE.match(text, end):
                end = template.end()
                if template["value"]:
                    values.append(depth)
        elif token[0] == "}":
            depth -= 1


def _export(exports: dict[str, str], match: re.Match[str]) -> str:
    """The text without its ``export``, and in ``exports`` what each exported
    name is in it."""
    if match["default"]:
        exports["default"] = match["named"] or _DEFAULT
        if match["unnamed"]:  # stays a declaration, which needs no ``;``
            return f"{match['unnamed']} {_DEFAULT} "
        return "" if match["named"] else f"const {_DEFAULT} ="
    if match["declared"]:
        exports[match["declared"]] = match["declared"]
    exports.update((name, own) for own, name in _pairs(match["names"] or ""))
    return ""


def _returned(exports: dict[str, str]) -> str:
    """The exports as ``import * as`` reads them: each when it is used."""
    names = (f"get {name}() {{ return {own}; }}" for name, own in exports.items())
    return f"{{ {', '.join(names)} }}"


class CardFiles:
    """The card files one page or sandbox loads, each imported one once. A file
    may only import from its card's own folder."""

    def __init__(self, limit: int) -> None:
        """``limit``: the most bytes one load reads."""
        self._limit = self._left = limit
        # The modification time of every file read or looked for.
        self.read: dict[Path, float | None] = {}
        # What each file exports that the page ran or this source holds, by name
        # with where the page has it, and the folder of its card.
        self._exported: dict[Path, dict[str, str]] = {}
        self._folders: dict[Path, Path] = {}
        # For the source being made: the files in it, those the page ran before
        # that it still has to wait for, and its text so far.
        self._joining: set[Path] = set()
        self._ran: set[Path] = set()
        self._parts: list[str] = []
        # Per file, what stands before its text to read its imports, and what it
        # exports from others, by name and by ``export *`` (``None``: a name two
        # of them have).
        self._bindings: dict[Path, list[str]] = {}
        self._passed_on: dict[Path, dict[str, str]] = {}
        self._stars: dict[Path, dict[str, str | None]] = {}

    def source(self, path: Path, module: bool, ran: Iterable[str] = ()) -> str:
        """The source to load for the card file ``path``: a module that imports
        files from its own folder has them joined in, any other file is what it
        holds. ``ran``: the files the page ran, which are not joined again.
        ``SourceTooLarge`` when they are more than the limit."""
        self.read[path] = mtime(path)
        self._start(ran)
        if not module:
            return self._read(path)
        file = path.resolve()
        if file in self._ran:  # another card's file imported it
            return f"await __runs[{_name(file)}];"
        self._folders[file] = file.parent
        # Another file may import the card's own, which runs once like any other.
        text, returned = self._linked(file, self._read(path))
        self._parts.append(
            f"__runs[{_name(file)}] = Promise.resolve();\n{text}\n"
            f";{_loaded(file)} = {returned};"
        )
        return "".join(self._parts)

    def later(self, path: Path, ran: Iterable[str]) -> str:
        """The source to load for a file asked for with ``import()``. The card
        can ask for any path: only one its files import is read."""
        if path not in self._folders:
            raise ValueError("no file of the card imports it")
        self._start(ran)
        self._have(path)
        name = _name(path)
        return (
            f"try {{ {''.join(self._parts)} __arrived({name}); }}"
            f" catch (e) {{ __arrived({name}, e || new Error('it failed')); }}"
        )

    def _start(self, ran: Iterable[str]) -> None:
        self._left = self._limit
        self._joining, self._parts = set(), []
        self._ran = {Path(file) for file in ran}
        self._exported = {f: e for f, e in self._exported.items() if f in self._ran}

    def _read(self, path: Path) -> str:
        with path.open("rb") as stream:
            source = stream.read(self._left + 1)
        if len(source) > self._left:
            raise SourceTooLarge(path)
        self._left -= len(source)
        return source.decode("utf-8")

    def _find(self, path: Path, source: str) -> Path | None:
        """The file ``source`` names in ``path``, if the card may import it."""
        folder = self._folders[path]
        found = (path.parent / source.split("?", 1)[0]).resolve()
        if not found.is_relative_to(folder):
            return None
        self.read.setdefault(found, mtime(found))
        self._folders.setdefault(found, folder)
        return found if found.is_file() else None

    def _linked(self, path: Path, text: str) -> tuple[str, str]:
        """``text`` with its imports read, before anything else in it as in a
        browser, from the files joined for them, and the object of its exports.
        An import that names no file of the card stays as it is; one that cannot
        be served throws."""
        self._joining.add(path)
        self._bindings[path], self._passed_on[path], self._stars[path] = [], {}, {}
        own: dict[str, str] = {}
        steps = (
            (_IMPORT, partial(self._import, path)),
            (_IMPORT_LATER, partial(self._import_later, path)),
            (_EXPORT, partial(_export, own)),
        )
        parts, end = [], 0
        for start in _keywords(text):
            for pattern, replace in steps:
                if match := pattern.match(text, start):
                    parts += [text[end:start], replace(match)]
                    end = match.end()
                    break
        # What another file has counts only where no export of its own does.
        others = {n: e for n, e in self._stars[path].items() if e is not None}
        others |= self._passed_on[path]
        self._exported[path] = others | {n: f"{_loaded(path)}.{n}" for n in own}
        linked = "".join([*self._bindings[path], *parts, text[end:]])
        return linked, _returned(others | own)

    def _have(self, path: Path) -> None:
        """Have the source hold ``path``, or wait for it where the page ran it."""
        if path in self._exported:
            if path in self._ran:
                self._ran.remove(path)
                self._parts.append(f"await __runs[{_name(path)}];\n")
        elif path not in self._joining:
            self._join(path)

    def _import(self, path: Path, match: re.Match[str]) -> str:
        found = self._find(path, match["source"])
        if found is None:
            return match[0]
        taken = _pairs(match["names"] or "")
        if match["default"]:
            taken.append(("default", match["default"]))
        self._have(found)
        exports = self._exported.get(found)
        if exports is None:
            binding = _throw(f"{match['source']} imports this file")
        elif missing := sorted({name for name, _ in taken} - exports.keys()):
            binding = _throw(f"no export {missing} found in {match['source']}")
        elif match["keyword"] == "export":
            self._pass_on(path, found, match, taken)
            return ""
        else:
            names = ", ".join(f"{name}: {local}" for name, local in taken)
            binding = f"const {{ {names} }} = {_loaded(found)};" if taken else ""
            if match["all"]:
                binding += f"const {match['all']} = {_loaded(found)};"
        self._bindings[path].append(binding)
        return ""

    def _pass_on(
        self,
        path: Path,
        found: Path,
        match: re.Match[str],
        taken: list[tuple[str, str]],
    ) -> None:
        """Keep what ``path`` exports from ``found``."""
        exported, stars = self._exported[found], self._stars[path]
        if match["all"]:
            self._passed_on[path][match["all"]] = _loaded(found)
        elif match["names"] is None:
            for name, where in exported.items():
                if name != "default":
                    # Two files that each have the name: ``path`` has none.
                    same = stars.get(name, where) == where
                    stars[name] = where if same else None
        self._passed_on[path].update((own, exported[name]) for name, own in taken)

    def _import_later(self, path: Path, match: re.Match[str]) -> str:
        found = self._find(path, match["source"])
        if found is None:
            return match[0]
        return f"__import({_name(found)})"

    def _join(self, path: Path) -> None:
        body, returned = self._linked(path, self._read(path))
        self._parts.append(
            f"await __run({_name(path)}, async () => {{ {body}\n"
            f"return {returned}; }});\n"
        )


class CardFileRuntime(JsRuntime):
    """A runtime that loads card files, also those a card asks for later."""

    _files: CardFiles

    @abstractmethod
    def _has_room(self, size: int) -> bool:
        """Whether a file that takes ``size`` once compiled may be loaded."""

    @abstractmethod
    def _allow_loading(self) -> None:
        """Before a file asked for later runs: it takes longer than what else a
        card does in one call."""

    def _files_ran(self) -> list[str]:
        ran: list[str] = self._js("ran", None)["value"]
        return ran

    def _load_wanted(self) -> bool:
        """One file at a time, so the caller's time limit holds between two."""
        try:
            file = self._js("wanted", None).get("value")
        except Exception:
            _LOGGER.debug("The page did not say which file it wants", exc_info=True)
            return False
        if not isinstance(file, str):
            return False
        try:
            source = self._files.later(Path(file), self._files_ran())
            if not self._has_room(compiled_size(source.encode())):
                raise MemoryError("no memory left for it")
            self._allow_loading()
            self._module(source)
        except Exception as err:
            _LOGGER.debug("Card file %s did not load", file, exc_info=True)
            why = f"{Path(file).name} did not load: {err}"
            self._js("arrived", {"file": file, "error": why})
        return True
