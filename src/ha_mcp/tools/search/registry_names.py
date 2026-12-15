"""The native registry-name mode of ha_search."""

from typing import Any

from ...client.exceptions import HomeAssistantConnectionError
from ...errors import ErrorCode, create_error_response, create_validation_error
from ...visibility.resolver import visibility_state_and_wire
from ..component_advice import component_unusable_warning
from ..component_api import ask_component, get_component_caps
from ..helpers import exception_to_structured_error, raise_tool_error


async def search_registry_names(
    client: Any, query: str, registry_type: str, offset: int, include_disabled: bool
) -> dict[str, Any]:
    """Return Core's ranked name matches per type, or explain why it could not."""
    visibility_active, _, _ = await visibility_state_and_wire()
    if visibility_active and registry_type not in {"area", "floor", "label"}:
        raise_tool_error(
            create_error_response(
                ErrorCode.CONFIG_INVALID,
                "The native name search cannot apply the active entity visibility filter to this type. Omit registry_type to search visible entities.",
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
        if reply is None:
            caps = await get_component_caps(client)
            raise_tool_error(
                create_error_response(
                    ErrorCode.COMPONENT_NOT_INSTALLED,
                    component_unusable_warning(
                        caps, "registry names were not searched"
                    ),
                )
            )
    except HomeAssistantConnectionError as exc:
        exception_to_structured_error(exc)
    if "invalid_type" in reply:
        raise_tool_error(
            create_validation_error(
                f"Unknown registry_type {reply['invalid_type']!r}. Home Assistant searches: {', '.join(reply['types'])}.",
                parameter="registry_type",
            )
        )
    matches = reply["registry_matches"]
    return {
        "success": True,
        "query": query,
        "registry_type": registry_type,
        "registry_matches": matches,
        "has_more": any("next_offset" in group for group in matches.values()),
    }
