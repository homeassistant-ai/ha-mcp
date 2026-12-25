"""The texts a Python file gives names, by the scope that binds each.

The native-contract scan reads a script handed to a frontend page by name from
here: a name resolves, as Python resolves it, to what the scope that binds it
gives it.
"""

from __future__ import annotations

import ast

from stand_in_syntax import literal_text  # type: ignore[import-not-found]

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
# The nodes whose names are their own: the scan enters each while it reads it.
SCOPES = (*_FUNCTIONS, *_COMPREHENSIONS, ast.ClassDef)


def text_of(node: ast.expr) -> str | None:
    """A string constant's text, an f-string's with ``x`` for each value, or
    that of texts added together; None when a part is not a text."""
    if isinstance(node, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.Constant) else "x" for v in node.values]
        return "".join(map(str, parts))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = text_of(node.left), text_of(node.right)
        return None if left is None or right is None else left + right
    text: str | None = literal_text(node)
    return text


# What the names of the scopes can hold at one point: by owner and name.
type _Held = dict[tuple[int, str], set[str]]


def _blocks(statement: ast.stmt) -> list[list[ast.stmt]]:
    """The statement lists inside ``statement``, each of which may run or not."""
    blocks = [
        getattr(statement, field, None) for field in ("body", "orelse", "finalbody")
    ]
    blocks += [handler.body for handler in getattr(statement, "handlers", [])]
    blocks += [case.body for case in getattr(statement, "cases", [])]
    return [block for block in blocks if isinstance(block, list) and block]


def _either(one: _Held, other: _Held) -> _Held:
    return {
        key: one.get(key, set()) | other.get(key, set()) for key in one.keys() | other
    }


def outer_parts(scope: ast.AST) -> list[ast.AST]:
    """The parts of ``scope`` Python evaluates in the scope around it: a
    comprehension's first iterable, a function's decorators and default
    values, a class's decorators and bases."""
    if isinstance(scope, _COMPREHENSIONS):
        return [scope.generators[0].iter]
    parts: list[ast.AST] = []
    if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        parts += scope.decorator_list
    if isinstance(scope, ast.ClassDef):
        parts += [*scope.bases, *(keyword.value for keyword in scope.keywords)]
    if isinstance(scope, _FUNCTIONS):
        defaults = [*scope.args.defaults, *scope.args.kw_defaults]
        parts += [default for default in defaults if default is not None]
    return parts


class ScriptNames:
    """What each scope of ``module`` binds, and the texts it gives a name."""

    def __init__(self, module: ast.Module) -> None:
        # Per scope: the names it binds, those it declares global or nonlocal,
        # and the texts given to a name of its own.
        self._binds: dict[int, set[str]] = {}
        self._declared: dict[int, dict[str, type]] = {}
        self._texts: dict[int, dict[str, set[str]]] = {}
        # The texts put together from parts, which no single string holds.
        self.joined: set[str] = set()
        self._module = module
        self._bindings(module, module)
        self._flow(module.body, [module], {})

    def _bindings(self, node: ast.AST, scope: ast.AST) -> None:
        """The names each scope binds or declares."""
        binds = self._binds.setdefault(id(scope), set())
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                declared = self._declared.setdefault(id(scope), {})
                declared.update(dict.fromkeys(child.names, type(child)))
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                kind = self._declared.get(id(scope), {}).get(child.id)
                # A name declared global is the module's.
                owner = self._module if kind is ast.Global else scope
                self._binds.setdefault(id(owner), set()).add(child.id)
            elif isinstance(
                child,
                (
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                    ast.ExceptHandler,
                ),
            ):
                if child.name:
                    binds.add(child.name)
            elif isinstance(child, ast.alias):
                binds.add((child.asname or child.name).partition(".")[0])
            inner = isinstance(child, SCOPES)
            if inner and isinstance(child, _FUNCTIONS):
                own = self._binds.setdefault(id(child), set())
                own.update(
                    a.arg for a in ast.walk(child.args) if isinstance(a, ast.arg)
                )
            self._bindings(child, child if inner else scope)

    def _owner(self, chain: list[ast.AST], name: str) -> ast.AST | None:
        """The scope ``name`` belongs to when read or written in ``chain[-1]``
        (``chain`` is the scopes around it, its own last); None for a name no
        scope here binds."""
        for depth, scope in enumerate(reversed(chain)):
            if depth and isinstance(scope, ast.ClassDef):
                continue  # a class body's names are not those of its methods
            declared = self._declared.get(id(scope), {}).get(name)
            if declared is ast.Global:
                return chain[0]
            if declared is ast.Nonlocal:
                continue
            if name in self._binds.get(id(scope), set()):
                return scope
        return None

    def _flow(self, body: list[ast.stmt], chain: list[ast.AST], held: _Held) -> _Held:
        """What each name can hold after ``body`` ran from ``held``: statements
        in their order, and either way of a branch."""
        for statement in body:
            if isinstance(statement, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                self._assigned(statement, chain, held)
            elif isinstance(
                statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                self._flow(statement.body, [*chain, statement], {})
            else:
                # Each block may run or not: an if's sides, a loop's body, a
                # try's handlers.
                for block in _blocks(statement):
                    held = _either(held, self._flow(block, chain, dict(held)))
        return held

    def _assigned(
        self,
        statement: ast.Assign | ast.AnnAssign | ast.AugAssign,
        chain: list[ast.AST],
        held: _Held,
    ) -> None:
        value = statement.value
        text = text_of(value) if value is not None else None
        targets = (
            statement.targets
            if isinstance(statement, ast.Assign)
            else [statement.target]
        )
        for target in targets:
            owner = (
                self._owner(chain, target.id) if isinstance(target, ast.Name) else None
            )
            if owner is None or not isinstance(target, ast.Name):
                continue
            key = (id(owner), target.id)
            added = isinstance(statement, ast.AugAssign)
            if text is None or (added and not isinstance(statement.op, ast.Add)):  # type: ignore[union-attr]
                now: set[str] = set()
            elif added:
                now = {before + text for before in held.get(key, set())}
            else:
                now = {text}
            if added or isinstance(value, ast.BinOp):
                self.joined |= now
            held[key] = now
            self._texts.setdefault(id(owner), {}).setdefault(target.id, set()).update(
                now
            )

    def texts(self, scopes: list[ast.AST], name: str) -> set[str]:
        """Every text ``name`` is given in the scope that owns it where the
        code inside ``scopes`` (innermost last) reads it; none for a name with
        no text, such as a parameter, which is its caller's."""
        owner = self._owner(scopes, name)
        if owner is None:
            return set()
        return self._texts.get(id(owner), {}).get(name, set())
