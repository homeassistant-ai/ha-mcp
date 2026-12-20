"""Optional instance digit that distinguishes tool names across HA servers.

When ``HAMCP_INSTANCE_IDENTIFIER`` is a single digit ``0``-``9``, every
exposed tool name ``ha_<name>`` becomes ``ha<digit>_<name>``. Unset or
empty leaves the historical ``ha_*`` names unchanged. Internal dispatch,
policies, and stored tool settings keep the canonical ``ha_*`` names.

A running server binds the digit it started with, so a later settings
save does not rename tools until restart.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

# Tokens that start with ``ha_`` but are not MCP tool names.
_NON_TOOL_TOKENS = frozenset(
    {
        "ha_auth_code_",
        "ha_config_entries",
        "ha_domains",
        "ha_entities",
        "ha_error",
        "ha_error_code",
        "ha_error_code_field",
        "ha_install",
        "ha_lang",
        "ha_language",
        "ha_request_queue",
        "ha_request_queue_depth_",
        "ha_services",
        "ha_timezone",
        "ha_token",
        "ha_tool_concurrency",
        "ha_url",
        "ha_version",
        "ha_x",
    }
)

_TOOL_TOKEN = re.compile(r"\bha_[A-Za-z][A-Za-z0-9_]*\b")
_DIGITS = frozenset("0123456789")
_BOUND_DIGIT: ContextVar[str | None] = ContextVar("ha_mcp_instance_digit", default=None)
_KNOWN_TOOL_NAMES: frozenset[str] = frozenset()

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

_SYNTHETIC_TOOL_NAMES = frozenset(
    {
        "ha_search_tools",
        "ha_call_read_tool",
        "ha_call_write_tool",
        "ha_call_delete_tool",
    }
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


def register_tool_names(names: Iterable[str]) -> None:
    """Remember canonical tool names so rewrites leave other ``ha_*`` text alone."""
    global _KNOWN_TOOL_NAMES
    from .renamed_tools import RENAMED_TOOLS

    _KNOWN_TOOL_NAMES = (
        frozenset(names) | _SYNTHETIC_TOOL_NAMES | frozenset(RENAMED_TOOLS)
    )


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


def rewrite_tool_names(text: str) -> str:
    """Rewrite canonical tool-name tokens in model-facing text."""
    digit = instance_digit()
    if not digit or not text:
        return text

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if token in _NON_TOOL_TOKENS or token.startswith("ha_mcp"):
            return token
        if _KNOWN_TOOL_NAMES and token not in _KNOWN_TOOL_NAMES:
            return token
        return f"ha{digit}_{token[3:]}"

    return _TOOL_TOKEN.sub(replace, text)


def rewrite_tool_names_in(value: Any) -> Any:
    """Rewrite tool-name tokens in strings nested in lists and dicts."""
    if isinstance(value, str):
        return rewrite_tool_names(value)
    if isinstance(value, list):
        return [rewrite_tool_names_in(item) for item in value]
    if isinstance(value, dict):
        return {key: rewrite_tool_names_in(item) for key, item in value.items()}
    return value
