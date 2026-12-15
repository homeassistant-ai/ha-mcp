"""The component's ``ha_mcp_tools/server_entry`` read.

Core's config entry rows carry no entry data, so only the component can tell
its in-process server entry from its other entries.
"""

from __future__ import annotations

from typing import Any

from .component_api import (
    ComponentDiscoveryError,
    ask_component,
    component_absent,
)


async def component_server_entry(client: Any) -> str | None:
    """The ID of the component's in-process server entry, or ``None``: it has
    no such entry, or no component is installed. A component that gives
    no usable answer raises, ``legacy_component_fallback`` or not: no other
    route here names the entry."""
    answer = await ask_component(client, "server_entry")
    if answer is None and not component_absent(client):
        raise ComponentDiscoveryError(
            "The ha_mcp_tools component gave no usable answer; "
            "this server's log says why."
        )
    return answer["entry_id"] if answer else None
