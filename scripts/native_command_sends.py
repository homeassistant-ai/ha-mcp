"""The Home Assistant commands the tools send, read from the server's source.

For ``scripts/native_command_coverage.py``. A send is a message with a
``type``, the first argument of a WebSocket client's ``send_command``, or a
call to Supervisor's API. Its parts are followed through constants, f-strings
and the arguments callers pass, so ``f"{kind}_registry/list"`` counts as every
registry it is called for. A command whose name only the caller of a tool
gives (``ha_call_service``'s ``ws_command``, Code Mode's ``ws_send``, the
integration command bridge) has no name in the source, so the escape hatches
never count.
"""

from __future__ import annotations

import ast
import itertools
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

from stand_in_reader import (  # type: ignore[import-not-found]
    COMPREHENSIONS,
    DEFINITIONS,
    FUNCTIONS,
    MARKER,
    TOO_MANY,
    UNKNOWN,
    FunctionKey,
    Module,
    Param,
    function_key,
)
from stand_in_resolver import Resolver  # type: ignore[import-not-found]
from stand_in_scopes import AsOf, Chain, Scope  # type: ignore[import-not-found]
from stand_in_syntax import (  # type: ignore[import-not-found]
    bound_argument,
    call_argument,
    literal_text,
)

ANY = "{}"  # a part of a command or path that is only known at run time
FIELD = re.compile(r"\{[^{}]*\}")  # a field of a format string
SEND_COMMAND = frozenset({"send_command", "subscribe_command"})
SUPERVISOR_CLIENT = "make_supervisor_httpx_client"
HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete"})
# The client's requests to Core, which serves Supervisor's API under a prefix.
CORE_REQUESTS = frozenset({"_request", "_raw_request"})
CORE_PROXY = "/hassio"
# Not tools: vendored code, the settings page's own calls, and the server's
# announcement of itself and its update check.
NOT_TOOLS = frozenset({"_vendor", "settings_ui", "app_discovery.py", "update_check.py"})

type Texts = tuple[str, ...]


class SourceReader(Resolver):
    """Every string an expression in a set of files can be."""

    def __init__(
        self, root: Path, files: Iterable[Path], runtime: dict[str, frozenset[str]]
    ) -> None:
        """``runtime`` gives the values of parameters the source cannot tell."""
        super().__init__(root, frozenset())
        self.runtime = runtime
        self.nodes: list[tuple[Module, ast.AST, Chain]] = []
        self.callers: dict[str, list[tuple[ast.Call, Chain]]] = defaultdict(list)
        self.definitions: dict[FunctionKey, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        for path in files:
            parts = path.relative_to(root).with_suffix("").parts
            name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            if name not in self.modules:
                self._read(name, path, path.relative_to(root).as_posix())
            module = self.modules[name]
            self._walk(module, module.tree, [module.top])

    def _walk(self, module: Module, node: ast.AST, chain: Chain) -> None:
        """Note every node with the scopes it is read in, and every call."""
        if isinstance(node, FUNCTIONS):
            self.definitions[function_key(module.name, node)] = node
        if isinstance(node, DEFINITIONS):
            inner = [*chain, self.scope_of(module, node, chain)]
            for child in ast.iter_child_nodes(node):
                # A method does not see the names its class body binds.
                method = isinstance(node, ast.ClassDef) and isinstance(
                    child, DEFINITIONS
                )
                self._walk(module, child, chain if method else inner)
            return
        if isinstance(node, COMPREHENSIONS):
            chain = [*chain, self.scope_of(module, node, chain)]
        place = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
        here = AsOf(chain, place)
        self.nodes.append((module, node, here))
        if isinstance(node, ast.Call):
            self.callers[_called_name(node)].append((node, here))
        for child in ast.iter_child_nodes(node):
            self._walk(module, child, chain)

    def _bind_node(
        self,
        scope: Scope,
        node: ast.AST,
        package: str,
        body: frozenset[int] = frozenset(),
    ) -> None:
        """``path, timeout = PATHS[action]`` binds what a loop over the table's
        values would."""
        if isinstance(node, ast.Assign) and (table := _looked_up(node.value)):
            every = ast.Call(ast.Attribute(table, "values", ast.Load()), [], [])
            loop = ast.For(node.targets[0], every, [node], [])
            node = ast.fix_missing_locations(ast.copy_location(loop, node))
        super()._bind_node(scope, node, package, body)

    def values(
        self, node: object, chain: Chain, seen: frozenset[int] = frozenset()
    ) -> set[str]:
        """``Resolver``'s, and what a table looked up by a variable holds,
        ``.format`` of a named template gives and ``.lower()`` is made from."""
        if id(node) not in seen:
            inner = seen | {id(node)}
            if (table := _looked_up(node)) is not None:
                held = self.dict_values(table, chain, inner)
                return {
                    t for v, own in held for t in self.values(v, own or chain, inner)
                }
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                text, method = node.func.value, node.func.attr
                if method in ("lower", "upper"):
                    return self.values(text, chain, inner)
                if method == "format" and literal_text(text) is None:
                    templates = self.values(text, chain, inner)
                    return {FIELD.sub(UNKNOWN, template) for template in templates}
        found: set[str] = super().values(node, chain, seen)
        return found

    def strings(self, parts: list[ast.expr], chain: Chain) -> set[Texts]:
        """Every combination of strings ``parts`` can be at one time."""
        values = [self.values(part, chain) for part in parts]
        found: set[Texts] = set()
        for texts in itertools.product(*values):
            found |= self._filled(texts, frozenset())
        return found

    def _filled(self, texts: Texts, seen: frozenset[FunctionKey]) -> set[Texts]:
        """``texts`` with the parameters in them replaced by what callers pass,
        one call at a time, so a path stays with its method."""
        marked = [int(m) for text in texts for m in MARKER.findall(text)]
        if not marked:
            return {tuple(_open(text) for text in texts)}
        function = self.params[marked[0]].function
        params = {i: p for i in marked if (p := self.params[i]).function == function}
        found: set[Texts] = set()
        for given in self._arguments(function, params, seen):
            filled = tuple(
                MARKER.sub(lambda m, g=given: g.get(int(m[1]), m[0]), text)
                for text in texts
            )
            found |= self._filled(filled, seen | {function})
        return found

    def _arguments(
        self,
        function: FunctionKey,
        params: dict[int, Param],
        seen: frozenset[FunctionKey],
    ) -> Iterator[dict[int, str]]:
        """What each call of ``function`` gives ``params``."""
        node = self.definitions.get(function)
        rows: list[list[list[str]]] = []
        if node is not None and function not in seen:
            rows = [
                [sorted(self._argument(node, param, call)) for param in params.values()]
                for call in self._calls(node, function)
            ]
        uncalled = [sorted(self._declared(node, param)) for param in params.values()]
        for row in rows or [uncalled]:
            for values in itertools.product(*row):
                yield dict(zip(params, values, strict=True))

    def _calls(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef, function: FunctionKey
    ) -> list[tuple[ast.Call, Chain]]:
        """The calls that reach ``node``: by what the callee resolves to, or for
        a method of an object the reader cannot follow, by its name."""
        found = []
        for call, here in self.callers[function[1]]:
            known = [
                target
                for target, _ in self.objects(call.func, here, frozenset())
                if isinstance(target, FUNCTIONS)
            ]
            method = id(node) in self.methods and isinstance(call.func, ast.Attribute)
            if node in known or (not known and method):
                found.append((call, here))
        return found

    def _argument(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        param: Param,
        call: tuple[ast.Call, Chain],
    ) -> set[str]:
        given: ast.expr | None = bound_argument(
            call[0], node, param.name, bound=id(node) in self.methods
        )
        chain = call[1]
        if given is None:
            default = self.defaults.get((param.function, param.name))
            if default is None:
                return {UNKNOWN}
            given, chain = default
        kind = param.mode.kind
        if kind == "value":
            found = self.values(given, chain)
        else:
            collect = self.items if kind == "item" else self.dict_values
            found = set().union(
                *(
                    self.values(value, own or chain)
                    for value, own in collect(
                        given, chain, frozenset(), param.mode.column
                    )
                )
            )
        if not found or UNKNOWN in found:
            return (found - {UNKNOWN}) | self._declared(node, param)
        return found

    def _declared(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef | None, param: Param
    ) -> set[str]:
        """The values a parameter's ``Literal`` annotation lists, or ``runtime``."""
        if param.name in self.runtime:
            return set(self.runtime[param.name])
        arguments = node.args if node else ast.arguments([], [], None, [], [], None, [])
        annotations = [
            arg.annotation
            for arg in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs)
            if arg.arg == param.name and arg.annotation is not None
        ]
        module = self.modules[param.function[0]]
        found = {
            text
            for annotation in annotations
            for text in self._literals(annotation, [module.top])
        }
        return found or {UNKNOWN}

    def _literals(self, annotation: ast.expr, chain: Chain) -> set[str]:
        found: set[str] = set()
        for node in ast.walk(annotation):
            if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "Literal":
                listed = node.slice
                values = listed.elts if isinstance(listed, ast.Tuple) else [listed]
                found |= {text for v in values if (text := literal_text(v)) is not None}
            elif isinstance(node, ast.Name):
                for target, own in self.objects(node, chain, frozenset()):
                    if isinstance(target, ast.Subscript):
                        found |= self._literals(target, own or chain)
        return found


def _looked_up(node: object) -> ast.expr | None:
    """The table of ``TABLE[key]`` or ``TABLE.get(key)``, for a key that is not
    written out."""
    if isinstance(node, ast.Subscript) and not isinstance(
        node.slice, (ast.Constant, ast.Slice, ast.Tuple)
    ):
        return node.value
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "get"
        and node.args
        and not isinstance(node.args[0], ast.Constant)
    ):
        return node.func.value
    return None


def _open(text: str) -> str:
    return str(text.replace(UNKNOWN, ANY).replace(TOO_MANY, ANY))


def _called_name(call: ast.Call) -> str:
    func = call.func
    return func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")


def _message(node: ast.AST) -> dict[str, ast.expr]:
    """The WebSocket message ``node`` writes: its type, and for Supervisor's
    API the endpoint and method beside it."""
    if isinstance(node, ast.Dict):
        return {
            text: value
            for key, value in zip(node.keys, node.values, strict=True)
            if key is not None and (text := literal_text(key)) is not None
        }
    if isinstance(node, ast.Assign):
        target = node.targets[0]
        if isinstance(target, ast.Subscript) and literal_text(target.slice) == "type":
            return {"type": node.value}
    if isinstance(node, ast.Call) and _called_name(node) in SEND_COMMAND:
        command = call_argument(node, 0, "command_type")
        return {} if command is None else {"type": command}
    return {}


def _http_request(call: ast.Call) -> tuple[ast.expr, ast.expr] | None:
    """The path and method of ``client.get(path)`` or ``client.request(method,
    path)``."""
    name = _called_name(call)
    if name in HTTP_VERBS and call.args:
        return call.args[0], ast.Constant(name)
    if (name == "request" or name in CORE_REQUESTS) and len(call.args) > 1:
        return call.args[1], call.args[0]
    return None


def _supervisor_clients(node: ast.AST) -> set[int]:
    """The calls ``node``'s body makes on the Supervisor client it opens."""
    if not isinstance(node, (ast.With, ast.AsyncWith)):
        return set()
    opened = {
        item.optional_vars.id
        for item in node.items
        if isinstance(item.optional_vars, ast.Name)
        and isinstance(item.context_expr, ast.Call)
        and _called_name(item.context_expr) == SUPERVISOR_CLIENT
    }
    return {
        id(call)
        for call in ast.walk(node)
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and isinstance(call.func.value, ast.Name)
        and call.func.value.id in opened
    }


class Sent:
    """What the tools send: WebSocket commands, Supervisor requests, and the
    commands whose name the source does not give, with where each stands."""

    def __init__(self, source: Path, runtime: dict[str, frozenset[str]]) -> None:
        self.commands: set[str] = set()
        self.requests: set[tuple[str, str]] = set()
        self.unnamed: dict[str, set[str]] = defaultdict(set)
        files = sorted(
            path
            for path in (source / "ha_mcp").rglob("*.py")
            if NOT_TOOLS.isdisjoint(path.relative_to(source).parts)
        )
        self.reader = SourceReader(source, files, runtime)
        to_supervisor: set[int] = set()
        for module, node, here in self.reader.nodes:
            to_supervisor |= _supervisor_clients(node)
            message = _message(node)
            where = f"{module.path}:{getattr(node, 'lineno', 0)}"
            if "type" in message:
                self._command(message["type"], here, where)
            if "type" in message and "endpoint" in message:
                method = message.get("method", ast.Constant("get"))
                self._request(message["endpoint"], method, here, where)
            elif isinstance(node, ast.Call) and (request := _http_request(node)):
                if id(node) in to_supervisor:
                    self._request(*request, here, where)
                elif _called_name(node) in CORE_REQUESTS:
                    self._request(*request, here, where, CORE_PROXY)

    def _command(self, command: ast.expr, here: Chain, where: str) -> None:
        for (text,) in self.reader.strings([command], here):
            if ANY in text:
                self.unnamed[text].add(where)
            else:
                self.commands.add(text)

    def _request(
        self,
        path: ast.expr,
        method: ast.expr,
        here: Chain,
        where: str,
        prefix: str = "",
    ) -> None:
        for text, verb in self.reader.strings([path, method], here):
            if text.startswith(f"{prefix}/"):
                self.requests.add((verb.upper(), text.removeprefix(prefix)))
            elif text.startswith(ANY) and not prefix:
                self.unnamed[f"{verb.upper()} {text}"].add(where)
