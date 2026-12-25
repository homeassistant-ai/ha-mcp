"""Whether tool security policies are in force on a server."""

from typing import Any

from .config import get_global_settings


def policies_enabled() -> bool:
    """Whether the switch is on."""
    return get_global_settings().enable_tool_security_policies


def policies_live(server: Any) -> bool:
    """Whether ``server`` holds calls for approval right now."""
    return policies_enabled() and getattr(server, "approval_queue", None) is not None


def approval_status(server: Any) -> dict[str, Any]:
    """``policies_live`` for the approval list, with a hint when it is off."""
    if policies_live(server):
        return {"policies_live": True}
    return {
        "policies_live": False,
        "hint": (
            "HA-MCP hint: no call is held for approval while tool security "
            "policies are off."
        ),
    }
