"""Search registry names through Core's authenticated Home Assistant LLM API."""

from typing import Any

import probatio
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
        "offset": msg["offset"],
    }
    if msg["registry_type"] != "all":
        args["type"] = msg["registry_type"]
    if msg["include_disabled"]:
        args["include_disabled"] = True
    try:
        result = await api.async_call_tool(
            llm.ToolInput(tool_name=_TOOL, tool_args=args)
        )
    except probatio.Invalid as exc:
        return {"result": {"error": str(exc)}}
    return {"result": result.data}


def command_specs() -> list[tuple[dict[Any, Any], Any, Any]]:
    """Leave type validation and pagination to the installed Core search tool."""
    schema = {
        vol.Required("type"): "ha_mcp_tools/registry_name_search",
        vol.Required("registry_type"): str,
        vol.Required("query"): str,
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("include_disabled", default=False): bool,
    }
    return [(schema, lambda hass, msg, *, result: result, _search)]
