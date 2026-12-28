"""Optional instance digit that distinguishes tool names across HA servers.

When ``HAMCP_INSTANCE_IDENTIFIER`` is a single digit ``0``-``9``, every
exposed tool name ``ha_<name>`` becomes ``ha<digit>_<name>``. Unset or
empty leaves the historical ``ha_*`` names unchanged. Internal dispatch,
policies, and stored tool settings keep the canonical ``ha_*`` names.

A running server binds the digit it started with, so a later settings
save does not rename tools until restart.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_DIGITS = frozenset("0123456789")
_BOUND_DIGIT: ContextVar[str | None] = ContextVar("ha_mcp_instance_digit", default=None)

INSTANCE_IDENTIFIER_CHOICES: tuple[str, ...] = (
    "",
    "0",
    "1",
    "2",
    "3",
    "4",
    "5",
    "6",
    "7",
    "8",
    "9",
)


def normalize_instance_identifier(value: object) -> str:
    """Return ``""`` or a single digit, else raise ``ValueError``."""
    if value is None:
        return ""
    if isinstance(value, bool):
        raise ValueError("must be a single digit 0-9, or empty")
    if isinstance(value, int):
        if 0 <= value <= 9:
            return str(value)
        raise ValueError("must be a single digit 0-9, or empty")
    if not isinstance(value, str):
        raise ValueError("must be a single digit 0-9, or empty")
    text = value.strip()
    if text == "":
        return ""
    if len(text) == 1 and text in _DIGITS:
        return text
    raise ValueError("must be a single digit 0-9, or empty")


def configured_instance_identifier() -> str:
    """The identifier in current settings, ignoring any server binding."""
    from .config import get_global_settings

    return normalize_instance_identifier(get_global_settings().instance_identifier)


def instance_digit() -> str:
    """The digit this call should use, or ``""`` when none is active."""
    bound = _BOUND_DIGIT.get()
    if bound is not None:
        return bound
    return configured_instance_identifier()


@contextmanager
def use_instance_identifier(digit: str) -> Iterator[None]:
    """Bind ``digit`` for the current server request or startup step."""
    token = _BOUND_DIGIT.set(normalize_instance_identifier(digit))
    try:
        yield
    finally:
        _BOUND_DIGIT.reset(token)


def expose_tool_name(name: str) -> str:
    """Map a canonical ``ha_*`` tool name to the name clients see."""
    digit = instance_digit()
    if not digit or not name.startswith("ha_"):
        return name
    return f"ha{digit}_{name[3:]}"


def canonical_tool_name(name: str) -> str:
    """Map an exposed ``ha<digit>_*`` name back to the canonical ``ha_*`` name."""
    digit = instance_digit()
    if not digit:
        return name
    prefix = f"ha{digit}_"
    if name.startswith(prefix):
        return f"ha_{name[len(prefix) :]}"
    return name


def canonical_config_tool_name(name: str) -> str:
    """Map any ``ha<digit>_*`` settings name to the canonical ``ha_*`` name.

    Stored settings and policy rules outlive the identifier a running
    server started with. A later settings save changes the pending digit
    immediately, so those names cannot be matched against that digit.
    """
    if (
        len(name) > 4
        and name.startswith("ha")
        and name[2] in _DIGITS
        and name[3] == "_"
    ):
        return f"ha_{name[4:]}"
    return name
