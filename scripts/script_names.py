"""The texts a Python file gives names, by the scope that binds each.

The native-contract scan reads a script handed to a frontend page by name from
here: a name resolves to what the nearest scope around the call binds it to.
"""

from __future__ import annotations

import ast

from stand_in_syntax import literal_text  # type: ignore[import-not-found]

_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_SCOPES = (*_FUNCTIONS, ast.ClassDef)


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


class ScriptNames:
    """What each scope of ``module`` binds: a name's texts, or the name alone
    for any other value."""

    def __init__(self, module: ast.Module) -> None:
        self._named: dict[int, dict[str, set[str]]] = {}
        # Per scope, the names it declares global or nonlocal.
        self._declared: dict[int, dict[str, type]] = {}
        # The texts put together from parts, which no single string holds.
        self.joined: set[str] = set()
        self._record(module, [module])

    def _record(self, node: ast.AST, chain: list[ast.AST]) -> None:
        """``chain`` is the scopes around ``node``, its own last."""
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.Global, ast.Nonlocal)):
                declared = self._declared.setdefault(id(chain[-1]), {})
                declared.update(dict.fromkeys(child.names, type(child)))
            elif isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                self._bound(chain, child.id)
            elif isinstance(child, (ast.Assign, ast.AnnAssign)) and child.value:
                text = text_of(child.value)
                targets = (
                    child.targets if isinstance(child, ast.Assign) else [child.target]
                )
                for target in targets:
                    if text is not None and isinstance(target, ast.Name):
                        self._bound(chain, target.id).add(text)
                        if isinstance(child.value, ast.BinOp):
                            self.joined.add(text)
            self._record(
                child, [*chain, child] if isinstance(child, _SCOPES) else chain
            )

    def _bound(self, chain: list[ast.AST], name: str) -> set[str]:
        """The texts of ``name`` in the scope a binding in ``chain[-1]`` is of."""
        scope = chain[-1]
        declared = self._declared.get(id(scope), {}).get(name)
        if declared is ast.Global:
            scope = chain[0]
        elif declared is ast.Nonlocal:
            functions = [s for s in chain[:-1] if isinstance(s, _FUNCTIONS)]
            scope = functions[-1] if functions else scope
        return self._named.setdefault(id(scope), {}).setdefault(name, set())

    def texts(self, scopes: list[ast.AST], name: str) -> set[str]:
        """Every text the nearest of ``scopes`` (innermost last) that binds
        ``name`` gives it; none for a parameter, which is its caller's. A class
        body's names are its own, not those of its methods."""
        for depth, scope in enumerate(reversed(scopes)):
            if depth and isinstance(scope, ast.ClassDef):
                continue
            bound = self._named.get(id(scope), {})
            if name in bound and not self._declared.get(id(scope), {}).get(name):
                return bound[name]
            arguments = getattr(scope, "args", None)
            if isinstance(arguments, ast.arguments) and any(
                isinstance(a, ast.arg) and a.arg == name for a in ast.walk(arguments)
            ):
                return set()
        return set()
