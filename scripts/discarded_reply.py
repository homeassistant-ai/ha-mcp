"""The native-contract check's ``discarded-reply`` rule.

A tool returns what Home Assistant answered and adds its own hints beside it
(docs/agents/native-core-contracts.md). An awaited call on the client that
stands as a statement of its own throws the answer away, so what the tool then
reports is its own account of the call. The rule reads that one statement: it
does not follow an answer that is kept in a name and never returned.
"""

from __future__ import annotations

import ast

# The client's calls that close or release its own connection or subscription.
NO_ANSWER = frozenset(
    {"aclose", "disconnect", "release_subscription", "unsubscribe_events"}
)


def discarded_reply(statement: ast.Expr) -> bool:
    """Whether ``statement`` awaits a method of a client (``client.x()``,
    ``self._client.x()``) and keeps no answer."""
    call = statement.value.value if isinstance(statement.value, ast.Await) else None
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
        return False
    owner = call.func.value
    return (
        call.func.attr not in NO_ANSWER
        and "client" in ast.unparse(owner).lower()
        # ``helper(client).x()`` is the helper's method, not the client's.
        and not any(isinstance(part, ast.Call) for part in ast.walk(owner))
    )
