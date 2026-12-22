"""Feature declarations for the shared component WebSocket surface."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant


@dataclass(frozen=True)
class ComponentCommand:
    """A short command name, request fields, async handler and server gate."""

    name: str
    schema: dict[Any, Any]
    handler: Callable[[HomeAssistant, dict[str, Any]], Awaitable[Any]]
    capability: str | None  # Only the info handshake has no gate.
