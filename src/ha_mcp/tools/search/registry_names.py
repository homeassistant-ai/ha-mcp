"""The native registry-name mode of ha_search."""

from typing import Any

from ...client.exceptions import HomeAssistantConnectionError
from ...errors import ErrorCode, create_error_response
from ...visibility.resolver import visibility_state_and_wire
from ..component_api import ask_component
from ..helpers import raise_tool_error


async def search_registry_names(
    client: Any, query: str, registry_type: str, offset: int, include_disabled: bool
) -> dict[str, Any]:
    """Return Core's typed, paged result, or explain why it could not be served."""
    visibility_active, _, _ = await visibility_state_and_wire()
    if visibility_active and registry_type not in {"area", "floor", "label"}:
        raise_tool_error(
            create_error_response(
                ErrorCode.CONFIG_INVALID,
                "Core's native name search cannot apply the active entity visibility filter to this type. Omit registry_type to search visible entities.",
            )
        )
    try:
        reply = await ask_component(
            client,
            "registry_name_search",
            query=query,
            registry_type=registry_type,
            offset=offset,
            include_disabled=include_disabled,
        )
    except HomeAssistantConnectionError:
        reply = None
    if reply is None:
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                "Registry name search requires a current ha_mcp_tools component and Core's search tool.",
            )
        )
    if "error" in reply:
        raise_tool_error(
            create_error_response(ErrorCode.VALIDATION_FAILED, str(reply["error"]))
        )
    return {"success": True, **reply}
