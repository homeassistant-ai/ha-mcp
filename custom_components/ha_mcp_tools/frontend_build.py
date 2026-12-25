"""The installed frontend's own JavaScript, indexed by source file.

Some Home Assistant rules and data live only in the frontend Core serves (the
``hass_frontend`` package). This module indexes that build's webpack modules by
the source files they were built from and holds the module runtime
(``ENGINE_JS``) with which the pages (``card_page``, ``page_host``) load them.
Only Home Assistant's own installed frontend code runs there.
"""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

from homeassistant.exceptions import HomeAssistantError

# A module factory takes (module, exports, require), trailing ones omitted when unused.
_MODULE_ID = r"\d+(?:e\d+)?"
_MOD_RE = re.compile(r"[{,](" + _MODULE_ID + r")\([\w$]+(?:,[\w$]+){0,2}\)\{")
# webpack's ``__webpack_require__.j``, set by the entry: ``r.j="59509"``.
_RUNTIME_ID_RE = re.compile(r'\b[\w$]+\.j="(\d+)"')
# The app runtime's chunk file name, ``u=e=>(({id:"name"}[e]||e)+"."+{id:"hash"}[e]+".js")``.
_CHUNK_MAP_RE = re.compile(
    r'\.u=([\w$]+)=>\(\(\{([^}]*)\}\[\1\]\|\|\1\)\+"\."\+\{([^}]*)\}\[\1\]\+"\.js"\)'
)
# Entrypoints end their registry with the module cache and require function.
_ENTRYPOINT_END_RE = re.compile(r"\},[\w$]+=\{\};function [\w$]+\(")
ENGINE_JS = r"""
var REG = {}, CACHE = {};
// QuickJS has no Intl. Declared, the frontend's own guards (Intl?.Collator)
// take their fallback instead of ending in a ReferenceError.
var Intl;
function load(id) {
  if (!REG[id]) {
    var src = __chunk(id);
    if (src) {
      var holder = {};
      new Function('exports_', src)(holder);
      var mods = holder.__webpack_modules__ || {};
      for (var k in mods) if (!REG[k]) REG[k] = mods[k];
    }
    // An absent module cannot provide browser-only dependencies.
    if (!REG[id]) REG[id] = function () {};
  }
}
function req(id) {
  id = String(id);
  if (CACHE[id]) return CACHE[id].exports;
  load(id);
  var module = (CACHE[id] = { exports: {} });
  try { REG[id](module, module.exports, req); }
  catch (e) { delete CACHE[id]; throw e; }
  return module.exports;
}
req.d = function (e, getters, values) {
  for (var k in getters || {}) Object.defineProperty(e, k, { enumerable: true, get: getters[k] });
  for (var v in values || {}) Object.defineProperty(e, v, { enumerable: true, value: values[v] });
};
req.r = function () {};
// webpack's getter of a CommonJS module's default export.
req.n = function (m) {
  var getter = m && m.__esModule ? function () { return m['default']; } : function () { return m; };
  req.d(getter, { a: getter });
  return getter;
};
req.nmd = function (m) { m.paths = []; m.children = m.children || []; return m; };
req.o = function (o, k) { return Object.prototype.hasOwnProperty.call(o, k); };
req.g = globalThis;
// webpack's namespace object for an imported JSON or CommonJS module.
req.t = function (value, mode) {
  if (mode & 1) value = req(value);
  if (mode & 8) return value;
  if (value && typeof value === 'object' && ((mode & 4) && value.__esModule ||
      (mode & 16) && typeof value.then === 'function')) return value;
  var ns = {}, getters = {};
  if ((mode & 2) && value && typeof value === 'object')
    Object.keys(value).forEach(function (k) { getters[k] = function () { return value[k]; }; });
  getters['default'] = function () { return value; };
  req.d(ns, getters);
  return ns;
};
// A chunk is read when one of its modules is required: nothing to fetch first.
req.e = function () { return Promise.resolve(); };
// An async module (frontend 20261028+ tile editor forms) only awaits a
// dependency that is a promise; handing back the loaded ones runs it in sync.
req.a = function (module, body) {
  var failure;
  body(function (deps) { return deps; }, function (e) { failure = e; });
  if (failure) throw failure;
};
"""


def _module_id(literal: str) -> str:
    """JavaScript indexes a factory written as 95e3 by the key 95000."""
    return str(int(Decimal(literal))) if "e" in literal else literal


_VLQ = {
    char: value
    for value, char in enumerate(
        "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
    )
}


def _source_path(name: str) -> str:
    """A source map's name of a frontend file, from its ``src/`` on."""
    return name[name.find("/src/") + 1 :].partition("?")[0]


def _segments(mappings: str) -> Iterator[tuple[tuple[int, int], int]]:
    """Each segment of a source map's ``mappings``: its (line, column) in the
    built file and the index of the source it comes from."""
    source = 0
    for line, segments in enumerate(mappings.split(";")):
        column = 0
        for segment in filter(None, segments.split(",")):
            fields: list[int] = []
            value = shift = 0
            for char in segment:
                digit = _VLQ[char]
                value |= (digit & 31) << shift
                shift += 5
                if not digit & 32:
                    fields.append(-(value >> 1) if value & 1 else value >> 1)
                    value = shift = 0
            column += fields[0]
            if len(fields) > 1:
                source += fields[1]
                yield (line, column), source


def _module_starts(text: str) -> tuple[list[tuple[int, int]], list[str]]:
    """The (line, column) of each module of a built file, and its id. A source
    map counts columns in UTF-16 units."""
    at: list[tuple[int, int]] = []
    ids: list[str] = []
    line = column = done = 0
    for m in _MOD_RE.finditer(text):
        passed = text[done : m.start()]
        if newlines := passed.count("\n"):
            line += newlines
            column = 0
            passed = passed[passed.rfind("\n") + 1 :]
        column += len(passed.encode("utf-16-le")) // 2
        done = m.start()
        at.append((line, column))
        ids.append(_module_id(m.group(1)))
    return at, ids


def unreadable(source: str, cause: object = None) -> HomeAssistantError:
    """The error for a frontend whose ``source`` is not laid out as its reader
    expects: what reading it hit (``cause``), when it hit an error, and that
    this HA-MCP may not match the frontend."""
    hit = f" ({cause})" if cause else ""
    return HomeAssistantError(
        f"The installed frontend's {source} could not be read{hit}; HA-MCP may "
        "be out of date for this frontend"
    )


class FrontendBuild:
    """The webpack modules of one installed frontend build."""

    def __init__(self, root: Path) -> None:
        # The frontend's files; its translations sit beside its modules.
        self.root = root
        self._dir = root / "frontend_latest"
        self._module_file: dict[str, Path] = {}
        self._source_files: dict[str, list[tuple[Path, int]]] | None = None
        self._located: dict[str, str | None] = {}
        self._runtime_id: str | None = None
        # The pages kept for this build, see ``page_host.kept_page``.
        self.kept_pages: dict[Any, Any] = {}
        self._index()

    def _index(self) -> None:
        for path in sorted(self._app_files(), key=lambda p: p.stat().st_size):
            text = path.read_text(encoding="utf-8")
            starts = [
                (m.start(), _module_id(m.group(1))) for m in _MOD_RE.finditer(text)
            ]
            for _, module_id in starts:
                self._module_file.setdefault(module_id, path)

    def _app_files(self) -> list[Path]:
        """The app entry and the chunks its runtime loads.

        Each entry point (app, onboarding, ...) and its chunks carry their own
        copy of a shared module under the same id, and loading a file loads all
        of its modules. Dashboards run under the app entry, whose runtime names
        its chunk files (webpack's ``__webpack_require__.u``)."""
        app = next(self._dir.glob("app.*.js"), None)
        if app is None:
            return []
        entry = app.read_text(encoding="utf-8")
        runtime_id = _RUNTIME_ID_RE.search(entry)
        chunk_map = _CHUNK_MAP_RE.search(entry)
        if runtime_id is None or chunk_map is None:
            raise ValueError("the app entry's runtime changed shape")
        self._runtime_id = runtime_id.group(1)
        names = dict(re.findall(r'(\d+):"([^"]+)"', chunk_map.group(2)))
        chunks = (
            self._dir / f"{names.get(chunk, chunk)}.{digest}.js"
            for chunk, digest in re.findall(r'(\d+):"([0-9a-f]+)"', chunk_map.group(3))
        )
        return [app, *(path for path in chunks if path.is_file())]

    def module_at(self, source: str) -> str | None:
        """The id of the module built from the frontend's source file
        ``source`` (``src/common/const.ts``), read from the build's source maps;
        None when this build has no such file or spreads it over modules."""
        if source not in self._located:
            found = {
                module_id
                for path, index in self._files_with(source)
                for module_id in self._modules_from(path, index)
            }
            self._located[source] = found.pop() if len(found) == 1 else None
        return self._located[source]

    def _files_with(self, source: str) -> list[tuple[Path, int]]:
        if self._source_files is None:
            files: dict[str, list[tuple[Path, int]]] = {}
            for path in sorted(set(self._module_file.values())):
                for i, name in enumerate(self._source_map(path).get("sources", [])):
                    files.setdefault(_source_path(name), []).append((path, i))
            # Set once complete: reads run at the same time on several threads.
            self._source_files = files
        return self._source_files.get(source, [])

    def _source_map(self, path: Path) -> dict[str, Any]:
        file = path.with_name(f"{path.name}.map")
        # A few chunks ship without a map.
        return json.loads(file.read_text("utf-8")) if file.is_file() else {}

    def _modules_from(self, path: Path, source: int) -> set[str]:
        at, ids = _module_starts(path.read_text(encoding="utf-8"))
        return {
            ids[index]
            for position, i in _segments(self._source_map(path)["mappings"])
            if i == source and (index := bisect_right(at, position) - 1) >= 0
        }

    def _chunk_source(self, module_id: str) -> str | None:
        path = self._module_file.get(module_id)
        if path is None:
            return None
        text = path.read_text(encoding="utf-8")
        if "__webpack_modules__=" in text:
            return text.replace("export const ", "exports_.")
        # core/app entrypoints keep dependencies in a local registry instead
        # of exporting a chunk. Capture that object without executing startup.
        factories = list(_MOD_RE.finditer(text))
        if not factories or text[factories[0].start()] != "{":
            return None
        end = _ENTRYPOINT_END_RE.search(text, factories[-1].end())
        if end is None:
            return None
        # Exclude runtime code entirely: its import.meta is module-only syntax,
        # even when an early return would prevent browser startup execution.
        return (
            "exports_.__webpack_modules__="
            + text[factories[0].start() : end.start() + 1]
            + ";"
        )
