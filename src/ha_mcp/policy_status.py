"""Whether tool security policies are in force on a server."""

from typing import Any

from .config import get_global_settings


def policies_enabled() -> bool:
    """Whether the switch is on."""
    return get_global_settings().enable_tool_security_policies


def policies_live(server: Any) -> bool:
    """Whether ``server`` holds calls for approval right now."""
    return policies_enabled() and getattr(server, "approval_queue", None) is not None


def policies_failsafe(server: Any) -> bool:
    """Whether the policies failed to load, so that every call needs approval
    while the switch is on."""
    return getattr(server, "policies_failsafe", False) is True
