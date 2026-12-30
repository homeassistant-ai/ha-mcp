"""Helpers of Core's LLM tools, under the public name 2027.1 gave them.

Core 2026.12 keeps both private, in the tool that uses them. Only for the 2027.1
beta: once 2027.1 is released, import the public names where they are used.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, cast

if TYPE_CHECKING:
    from datetime import datetime

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant


def datetime_parser() -> Callable[[str], datetime | None]:
    """A tool argument's time in UTC, local without an offset; ``None`` when it
    is not one."""
    from homeassistant.helpers import llm

    parse = getattr(llm, "parse_datetime_as_utc", None)
    if parse is None:
        from homeassistant.components.system_log.llm import _parse_time as parse
    return cast("Callable[[str], datetime | None]", parse)


def short_entry_resolver() -> Callable[[HomeAssistant, str], ConfigEntry]:
    """The entry a short id (``<domain>:<suffix>``) names; raises when none does."""
    from homeassistant.helpers import llm

    resolve = getattr(llm, "async_resolve_short_config_entry_id", None)
    if resolve is None:
        from homeassistant.components.config.llm import (
            _resolve_short_entry_id as resolve,
        )
    return cast("Callable[[HomeAssistant, str], ConfigEntry]", resolve)
