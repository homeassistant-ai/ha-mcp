"""A config write whose reload Core refuses, since 2027.1."""

from __future__ import annotations

import asyncio
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError


def allow_refused_reload(hass: HomeAssistant) -> None:
    """Core reloads after a write in a task it never awaits. Since 2027.1 a
    refused reload raises there, asyncio reports it as never retrieved, and the
    ``hass`` fixture would fail the test with it at teardown."""
    report = hass.loop.get_exception_handler()

    def handle(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
        if isinstance(context.get("exception"), HomeAssistantError):
            return
        if report is None:
            loop.default_exception_handler(context)
        else:
            report(loop, context)

    hass.loop.set_exception_handler(handle)
