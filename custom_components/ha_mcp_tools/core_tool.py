"""Core's own LLM tools, called in process as a WebSocket command's user.

They belong to Core's Home Assistant LLM API, which needs no ``mcp_server``
entry and no conversation agent. Arguments go to Core unchecked and its answer
comes back whole: the tool's own schema is what validates a call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant

# Each command runs one of Core's tools: ``ha_mcp_tools/<command>`` -> tool.
_TOOL_COMMANDS = {
    "integration_search": "config__search_integrations",
    "name_search": "search__search",
}
CAPABILITIES = list(_TOOL_COMMANDS)


async def call_core_tool(
    hass: HomeAssistant, context: Context, tool: str, args: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    """Core's tool answer: ``(True, answer)`` or ``(False, error data)``."""
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    llm_context = llm.LLMContext(
        platform=DOMAIN,
        context=context,
        language=hass.config.language,
        assistant="conversation",
        device_id=None,
    )
    try:
        api = await llm.async_get_api(hass, llm.LLM_API_HOME_ASSISTANT, llm_context)
        result = await api.async_call_tool(
            llm.ToolInput(tool_name=tool, tool_args=args)
        )
    except (HomeAssistantError, probatio.Invalid) as err:
        # The shape Core's chat log gives a tool call that raises.
        text = str(err)
        return False, {
            "error": type(err).__name__,
            **({"error_text": text} if text else {}),
        }
    return not (result.error or "error" in result.data), dict(result.data)


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) rows websocket_api registers, one per
    Core tool, each with ``search`` as the tool's arguments."""
    return [_command_spec(vol, name, tool) for name, tool in _TOOL_COMMANDS.items()]


def _command_spec(vol: Any, name: str, tool: str) -> tuple[dict[Any, Any], Any, Any]:
    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        ok, answer = await call_core_tool(
            hass, msg["ha_mcp_context"], tool, msg["search"]
        )
        return {"result": {"ok": ok, "answer" if ok else "error": answer}}

    def do_core_tool(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return (
        {vol.Required("type"): f"ha_mcp_tools/{name}", vol.Required("search"): dict},
        do_core_tool,
        prep,
    )
