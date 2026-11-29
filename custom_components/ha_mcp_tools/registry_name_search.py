"""Search registry names through Core's authenticated Home Assistant LLM API."""

from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm

_TOOL = "search__search"


async def _search(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    context = llm.LLMContext(
        platform="ha_mcp_tools",
        assistant="ha_mcp_tools",
        context=msg["ha_mcp_context"],
        language=hass.config.language,
        device_id=None,
    )
    api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, context)
    if not any(tool.name == _TOOL for tool in api.tools):
        return {"result": {"error": "Core's search tool is unavailable."}}
    args = {
        "query": msg["query"],
        "type": msg["registry_type"],
        "offset": msg["offset"],
    }
    if msg["include_disabled"]:
        args["include_disabled"] = True
    result = await api.async_call_tool(llm.ToolInput(tool_name=_TOOL, tool_args=args))
    return {"result": result.data}


def command_specs() -> list[tuple[dict[Any, Any], Any, Any]]:
    """Register the four non-entity registries on the admin-gated connection."""
    schema = {
        vol.Required("type"): "ha_mcp_tools/registry_name_search",
        vol.Required("registry_type"): vol.In(("device", "area", "floor", "label")),
        vol.Required("query"): str,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("include_disabled", default=False): bool,
    }
    return [(schema, lambda hass, msg, *, result: result, _search)]
