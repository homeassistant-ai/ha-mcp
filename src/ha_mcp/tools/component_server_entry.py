"""The component's ``ha_mcp_tools/server_entry`` read.

Core's config entry rows carry no entry data, so only the component can tell
its in-process server entry from its other entries.
"""

from __future__ import annotations

from typing import Any

from .component_api import ask_component


async def component_server_entry(client: Any) -> str | None:
    """The ID of the component's in-process server entry, or ``None``: it has
    no such entry, or no component answers. A failing component raises, except
    under ``legacy_component_fallback``."""
    answer = await ask_component(client, "server_entry")
    return answer["entry_id"] if answer else None
