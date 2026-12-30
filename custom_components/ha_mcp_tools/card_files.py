"""A custom card's file, with the files it imports.

A browser fetches what a module imports. QuickJS here has no module loader, so
the files a card is split into are joined into the one that is loaded, and one
it asks for later (``import()``, as for its visual editor) is loaded then. Not
joined, and then the card does not load: files that import each other, and of
``export const`` a destructured name or any but the first of several.
"""

from __future__ import annotations

import json
import logging
import re
from abc import abstractmethod
from functools import partial
from pathlib import Path

from .card_runtime import JsRuntime, compiled_size

_LOGGER = logging.getLogger(__name__)

# What the joined files need in the page; ``wanted`` and ``arrived`` are ops of
# the page's own source, as nothing may be compiled beside the cards.
FILES_JS = r"""
var __files = {}, __wanted = [], __asked = {};
function __import(file) {
  if (!__asked[file]) {
    var asked = __asked[file] = {};
    asked.promise = new Promise(function (ok, no) { asked.ok = ok; asked.no = no; });
    __wanted.push(file);
  }
  return __asked[file].promise;
}
function __arrived(file, error) {
  if (!error && !__files[file]) error = new Error('it failed when it was loaded before');
  if (error) __asked[file].no(error); else __asked[file].ok(__files[file]);
}
"""

_NAMES = r"\{(?P<names>[^{}]*)\}"
_SOURCE = r"""(?P<quote>["'])(?P<source>\.{1,2}/[^"'\n]+)(?P=quote)\s*;?"""
# ``\s*+`` gives nothing back, so a long run of spaces is read once.
_IMPORT = re.compile(
    r"(?<![\w$.])import\s*+"
    rf"(?:(?:(?P<default>[\w$]++)\s*+,?\s*+)?(?:{_NAMES}|\*\s*+as\s+(?P<all>[\w$]++))?"
    rf"\s*+from\s*+)?{_SOURCE}"
)
_EXPORT_FROM = re.compile(
    rf"(?<![\w$.])export\s*+(?:{_NAMES}|\*(?:\s*+as\s+(?P<all>[\w$]++))?)"
    rf"\s*+from\s*+{_SOURCE}"
)
_IMPORT_LATER = re.compile(
    r"""(?<![\w$.])import\s*+\(\s*+(["'`])(?P<source>\.{1,2}/[^"'`$\n]+)\1\s*+\)"""
)
_EXPORT = re.compile(
    rf"(?<![\w$.])export(?:\s*+{_NAMES}\s*+;?|\s++(?P<default>default\b(?:\s++(?="
    r"(?:async\s++)?(?:class|function)\b[\s*]*+(?!extends\b)(?P<named>[\w$]++)))?)|"
    r"\s++(?=(?:async\s++)?(?:const|let|var|class|function)\b[\s*]*+"
    r"(?P<declared>[\w$]++)))"
)
_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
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


def _loaded(path: Path) -> str:
    """Where the page keeps what the file ``path`` exports."""
    return f"__files[{json.dumps(str(path))}]"


def _exports(text: str) -> tuple[str, dict[str, str]]:
    """``text`` without its exports, and what each exported name is in it."""
    exports: dict[str, str] = {}

    def replace(match: re.Match[str]) -> str:
        if match["default"]:
            exports["default"] = match["named"] or _DEFAULT
            return "" if match["named"] else f"const {_DEFAULT} ="
        if match["declared"]:
            exports[match["declared"]] = match["declared"]
        exports.update((name, own) for own, name in _pairs(match["names"] or ""))
        return ""

    return _EXPORT.sub(replace, text), exports


def _returned(exports: dict[str, str]) -> str:
    """The exports as an importer reads them: each when it is used, so that one
    found in a comment, which names nothing, does no harm."""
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
        # What each joined file exports, and the folder of its card.
        self._exported: dict[Path, set[str]] = {}
        self._folders: dict[Path, Path] = {}
        self._joining: set[Path] = set()
        self._parts: list[str] = []
        # What a file exports from others: each name, and where the page has it.
        self._passed_on: dict[Path, dict[str, str]] = {}

    def source(self, path: Path, module: bool) -> str:
        """The source to load for the card file ``path``: a module that imports
        files from its own folder has them joined in, any other file is what it
        holds. ``SourceTooLarge`` when they are more than the limit."""
        self.read[path] = mtime(path)
        self._start()
        text = self._read(path)
        if not module:
            return text
        file = path.resolve()
        self._folders[file] = file.parent
        text = self._linked(file, text)
        if any("__import(" in part for part in [*self._parts, text]):
            # A file loaded later may import the card's own file, whose text keeps
            # its exports: a default one without a name cannot be read.
            exports = self._passed_on[file] | _exports(text)[1]
            if exports.get("default") == _DEFAULT:
                del exports["default"]
            self._exported[file] = set(exports)
            text += f"\n;{_loaded(file)} = {_returned(exports)};"
        return "".join([*self._parts, text])

    def later(self, path: Path) -> str:
        """The source to load for a file asked for with ``import()``. The card
        can ask for any path: only one its files import is read."""
        if path not in self._folders:
            raise ValueError("no file of the card imports it")
        self._start()
        if path not in self._exported:
            self._join(path)
        name = json.dumps(str(path))
        return (
            f"try {{ {''.join(self._parts)} __arrived({name}); }}"
            f" catch (e) {{ __arrived({name}, e || new Error('it failed')); }}"
        )

    def discard(self) -> None:
        """The source last made is not loaded after all."""
        for file in self._joining:
            self._exported.pop(file, None)

    def _start(self) -> None:
        self._left = self._limit
        self._joining, self._parts = set(), []

    def _read(self, path: Path) -> str:
        try:
            with path.open("rb") as stream:
                source = stream.read(self._left + 1)
            if len(source) > self._left:
                raise SourceTooLarge(path)
            self._left -= len(source)
            return source.decode("utf-8")
        except OSError, ValueError:
            self.discard()
            raise

    def _find(self, path: Path, source: str) -> Path | None:
        """The file ``source`` names in ``path``, if the card may import it."""
        folder = self._folders[path]
        found = (path.parent / source.split("?", 1)[0]).resolve()
        if not found.is_relative_to(folder):
            return None
        self.read.setdefault(found, mtime(found))
        self._folders.setdefault(found, folder)
        return found if found.is_file() else None

    def _linked(self, path: Path, text: str) -> str:
        """``text`` with its imports read from the files joined for them. One
        that names no file of the card stays as it is; one that cannot be served
        throws where it stood, which does nothing in a comment."""
        self._joining.add(path)
        self._passed_on[path] = {}
        text = _EXPORT_FROM.sub(partial(self._pass_on, path), text)
        text = _IMPORT.sub(partial(self._import, path), text)
        return _IMPORT_LATER.sub(partial(self._import_later, path), text)

    def _serve(
        self, path: Path, match: re.Match[str], taken: list[tuple[str, str]]
    ) -> Path | str:
        """The file ``path`` takes the names from, joined, or what stands in
        place of the match."""
        found = self._find(path, match["source"])
        if found is None:
            return match[0]
        if found not in self._exported and found not in self._joining:
            self._join(found)
        exports = self._exported.get(found)
        if exports is None:
            return _throw(f"{match['source']} imports this file")
        if missing := sorted({name for name, _ in taken} - exports):
            return _throw(f"no export {missing} found in {match['source']}")
        return found

    def _import(self, path: Path, match: re.Match[str]) -> str:
        taken = _pairs(match["names"] or "")
        if match["default"]:
            taken.append(("default", match["default"]))
        found = self._serve(path, match, taken)
        if isinstance(found, str):
            return found
        names = ", ".join(f"{name}: {local}" for name, local in taken)
        linked = f"const {{ {names} }} = {_loaded(found)};" if taken else ""
        if match["all"]:
            linked += f"const {match['all']} = {_loaded(found)};"
        return linked

    def _pass_on(self, path: Path, match: re.Match[str]) -> str:
        """``export ... from``: kept in ``_passed_on``."""
        taken = _pairs(match["names"] or "")
        found = self._serve(path, match, taken)
        if isinstance(found, str):
            return found
        passed_on = self._passed_on[path]
        if match["all"]:
            passed_on[match["all"]] = _loaded(found)
        elif match["names"] is None:
            # Any other export of the same name wins.
            for name in sorted(self._exported[found] - {"default"}):
                passed_on.setdefault(name, f"{_loaded(found)}.{name}")
        passed_on.update((own, f"{_loaded(found)}.{name}") for name, own in taken)
        return ""

    def _import_later(self, path: Path, match: re.Match[str]) -> str:
        found = self._find(path, match["source"])
        return f"__import({json.dumps(str(found))})" if found else match[0]

    def _join(self, path: Path) -> None:
        body, exports = _exports(self._linked(path, self._read(path)))
        exports = self._passed_on[path] | exports
        self._parts.append(
            f"{_loaded(path)} = await (async () => {{ {body}\n"
            f"return {_returned(exports)}; }})();\n"
        )
        self._exported[path] = set(exports)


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

    def _load_module(self, source: str) -> int:
        """``_module`` for a source of ``_files``."""
        try:
            return self._module(source)
        except Exception:
            # It did not compile, so none of its files ran.
            self._files.discard()
            raise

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
            source = self._files.later(Path(file))
            if not self._has_room(compiled_size(source.encode())):
                self._files.discard()
                raise MemoryError("no memory left for it")
            self._allow_loading()
            self._load_module(source)
        except Exception as err:
            _LOGGER.debug("Card file %s did not load", file, exc_info=True)
            why = f"{Path(file).name} did not load: {err}"
            self._js("arrived", {"file": file, "error": why})
        return True
