"""The native-contract check's ``discarded-reply`` rule.

A tool returns what Home Assistant answered and adds its own hints beside it
(docs/agents/native-core-contracts.md). An awaited call that stands as a
statement of its own throws the answer away. The rule goes by names in that one
statement, so it also matches a call Home Assistant answers with nothing and one
sent only to see whether it is refused, and it does not follow an answer that is
kept in a name and never returned.
"""

from __future__ import annotations

import ast

# The methods that send a command, whatever the object is called (``ws``, ``self``).
SENDS = frozenset({"call_service", "run_ws_command", "send_command"})
# The client's calls that close or release its own connection or subscription.
NO_ANSWER = frozenset(
    {"aclose", "close", "disconnect", "release_subscription", "unsubscribe_events"}
)


def discarded_reply(statement: ast.Expr) -> bool:
    """Whether ``statement`` awaits one of ``SENDS``, or a public method of an
    object named ``*client*``, and keeps no answer."""
    call = statement.value.value if isinstance(statement.value, ast.Await) else None
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)):
        return False
    method, owner = call.func.attr, call.func.value
    if method in SENDS:
        return True
    name = owner.attr if isinstance(owner, ast.Attribute) else ast.unparse(owner)
    return (
        isinstance(owner, (ast.Name, ast.Attribute))
        and "client" in name.lower()
        and method not in NO_ANSWER
        and not method.startswith("_")
    )
