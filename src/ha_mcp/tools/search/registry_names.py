"""The native registry-name mode of ha_search."""

from typing import Any

from ...visibility.resolver import visibility_state_and_wire
from ..component_api import ask_component


async def search_registry_names(
    client: Any, query: str, registry_type: str, offset: int, include_disabled: bool
) -> dict[str, Any]:
    """Return Core's typed, paged result, or explain why it could not be served."""
    visibility_active, _, _ = await visibility_state_and_wire()
    if visibility_active and registry_type == "device":
        reason = "Core's device name search cannot apply the active entity visibility filter."
    else:
        reply = await ask_component(
            client,
            "registry_name_search",
            query=query,
            registry_type=registry_type,
            offset=offset,
            include_disabled=include_disabled,
        )
        if reply is not None:
            return reply
        reason = "Registry name search requires a current ha_mcp_tools component and Core's search tool."
    return {
        "success": False,
        "partial": True,
        "partial_reason": reason,
        "warnings": [reason],
    }
