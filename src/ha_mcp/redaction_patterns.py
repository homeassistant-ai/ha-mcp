"""The entries of ``redact_app_option_keys``, and the text patterns among them.

An entry with text in front of a ``*`` is a pattern (#3567): whatever the ``*``
stands for is hidden in the text of any tool response, wherever it appears.
``://*@`` hides the credentials in a URL. Every other entry is a name, see
:mod:`ha_mcp.redaction`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from functools import lru_cache
from typing import Any

from .config import get_global_settings


def listed_items() -> tuple[list[str], tuple[re.Pattern[str], ...]]:
    """The names the operator lists, scope included, and the patterns."""
    return _parse(get_global_settings().redact_app_option_keys)


@lru_cache(maxsize=1)
def _parse(listed: str) -> tuple[list[str], tuple[re.Pattern[str], ...]]:
    names: list[str] = []
    patterns: list[re.Pattern[str]] = []
    for entry in filter(None, map(str.strip, re.split(r"[,\n]", listed))):
        before, star, after = entry.partition("*")
        if not (before and star):
            names.append(entry)
            continue
        # After a slash the ``*`` stays in that part of the URL or path, so
        # ``://*@`` leaves ``https://example.com/@name`` alone. It reaches to
        # the last ``after``: a password can hold an ``@`` of its own.
        hidden = r'[^\s"/]+' if before.endswith("/") else r'[^\s"]+'
        patterns.append(re.compile(f"{re.escape(before)}({hidden}){re.escape(after)}"))
    return names, tuple(patterns)


def hide_listed_patterns(
    text: str, secrets: Sequence[str], marker: str, scrub: Callable[[Any], Any]
) -> str:
    """``text`` with ``marker`` for what the ``*`` of each pattern stands for,
    and for each of the ``secrets`` when a pattern matches.

    Both are found in the same text: replacing one first would hide a match of
    the other or leave part of it. JSON text is parsed and its strings go
    through ``scrub``: an escaped quote or line break in it would hide a match
    or join two lines.
    """
    patterns = listed_items()[1]
    if not patterns:
        return text
    parsed = _json_value(text)
    if parsed is None:
        return _hide_in_plain_text(text, secrets, marker, patterns)
    # A secret that is JSON itself is no longer found as text once it is parsed.
    hidden = _hide_values(parsed, _json_secrets(tuple(secrets)), marker)
    if hidden == marker:
        return marker
    hidden = scrub(hidden)
    if hidden == parsed:
        return text
    return json.dumps(hidden, indent=2, ensure_ascii=False)


def _json_value(text: str) -> Any:
    """The object, list or string that ``text`` is as JSON, else None."""
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, (dict, list, str)) else None


@lru_cache(maxsize=2)
def _json_secrets(secrets: tuple[str, ...]) -> list[Any]:
    return [value for value in map(_json_value, secrets) if value is not None]


def _hide_values(value: Any, secrets: list[Any], marker: str) -> Any:
    """``value`` with ``marker`` for each value in it that is one of ``secrets``."""
    if value in secrets:
        return marker
    if isinstance(value, dict):
        return {k: _hide_values(v, secrets, marker) for k, v in value.items()}
    if isinstance(value, list):
        return [_hide_values(item, secrets, marker) for item in value]
    return value


def _hide_in_plain_text(
    text: str,
    secrets: Sequence[str],
    marker: str,
    patterns: Sequence[re.Pattern[str]],
) -> str:
    # A lone ``*`` is the entry itself, as a read of the settings shows it.
    spans = [
        match.span(1)
        for pattern in patterns
        for match in pattern.finditer(text)
        if match[1] != "*"
    ]
    if not spans:
        return text
    for secret in secrets:
        spans += [match.span() for match in re.finditer(re.escape(secret), text)]
    shown: list[str] = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            shown += [text[end:start], marker]
        end = max(end, stop)
    return "".join([*shown, text[end:]])
