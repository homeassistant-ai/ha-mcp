"""The name-search mode of ha_search: Core's own ``search__search``, run by
the component and answered whole."""

from typing import Any

from ...client.exceptions import HomeAssistantConnectionError
from ...errors import ErrorCode, create_error_response
from ...visibility.resolver import visibility_state_and_wire
from ..component_advice import component_unusable_warning
from ..component_api import ask_component, core_tool_answer, get_component_caps
from ..helpers import exception_to_structured_error, raise_tool_error


async def search_registry_names(
    client: Any, query: str, registry_type: str, offset: int, include_disabled: bool
) -> dict[str, Any]:
    """Core's name search answer, or explain why there is none."""
    visibility_active, _, _ = await visibility_state_and_wire()
    if visibility_active and registry_type not in {"area", "floor", "label"}:
        raise_tool_error(
            create_error_response(
                ErrorCode.CONFIG_INVALID,
                "The native name search cannot apply the active entity visibility filter to this type. Omit registry_type to search visible entities.",
            )
        )
    search: dict[str, Any] = {
        "query": query,
        "offset": offset,
        "include_disabled": include_disabled,
    }
    if registry_type != "all":
        search["type"] = registry_type
    try:
        reply = await ask_component(client, "name_search", search=search)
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
    return {
        "success": True,
        "query": query,
        "registry_type": registry_type,
        "registry_matches": core_tool_answer("name_search", reply),
    }
