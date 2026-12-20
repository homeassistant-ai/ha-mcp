"""LLM API tools, called in process as a WebSocket command's user.

Core's own belong to its Home Assistant LLM API, which needs no ``mcp_server``
entry and no conversation agent; ``llm_tool_call`` reaches the tools of every
other API registered in Core the same way. Arguments go to the tool unchecked
and its answer comes back whole: the tool's own schema is what validates a call.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)
# Each command runs one of Core's tools: ``ha_mcp_tools/<command>`` -> tool.
_TOOL_COMMANDS = {
    "integration_search": "config__search_integrations",
    "name_search": "search__search",
}
CAPABILITIES = list(_TOOL_COMMANDS)
WS_LLM_TOOL_CALL = "ha_mcp_tools/llm_tool_call"
# Also: llm_tools takes ``api``, ``tool`` and ``build`` and returns ``api_prompt``.
LLM_TOOL_CALL_CAPABILITY = "llm_tool_call"


def llm_context(hass: HomeAssistant, context: Context) -> llm.LLMContext:
    """A ``conversation`` assistant with no device or agent, for the user who
    sent the command."""
    from homeassistant.helpers import llm

    return llm.LLMContext(
        platform=DOMAIN,
        context=context,
        language=hass.config.language,
        assistant="conversation",
        device_id=None,
    )


def is_own_api(api_id: str) -> bool:
    """Whether ``api_id`` is one of the APIs ha-mcp itself registers."""
    return api_id.startswith(f"{DOMAIN}-")


def _raised(err: Exception) -> dict[str, Any]:
    """The shape Core's chat log gives a tool call that raises."""
    text = str(err)
    return {"error": type(err).__name__, **({"error_text": text} if text else {})}


async def call_core_tool(
    hass: HomeAssistant, context: Context, tool: str, args: dict[str, Any]
) -> tuple[bool, dict[str, Any]]:
    """Core's tool answer: ``(True, answer)`` or ``(False, error data)``."""
    (answer,) = await call_core_tool_each(hass, context, tool, [args])
    return answer


async def call_core_tool_each(
    hass: HomeAssistant, context: Context, tool: str, args_list: list[dict[str, Any]]
) -> list[tuple[bool, dict[str, Any]]]:
    """Core's answer to each call of one tool, all from one instance of Core's API."""
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    try:
        api = await llm.async_get_api(
            hass, llm.LLM_API_HOME_ASSISTANT, llm_context(hass, context)
        )
    except (HomeAssistantError, probatio.Invalid) as err:
        return [(False, _raised(err))] * len(args_list)

    async def answer(args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
        try:
            result = await api.async_call_tool(
                llm.ToolInput(tool_name=tool, tool_args=args)
            )
        except (HomeAssistantError, probatio.Invalid) as err:
            return False, _raised(err)
        return not (result.error or "error" in result.data), dict(result.data)

    return [await answer(args) for args in args_list]


async def _call_llm_tool(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Call a tool of any LLM API but ha-mcp's own, as the command's user.

    Core and the API keep their own admin checks. ``read_only`` leaves only the
    tools Core annotates as read-only callable, the rule Core's MCP server
    applies. The reply is Core's ``ToolResult`` whole (``result``), what the
    call raised (``raised``), or why it was not made (``refused``).
    """
    from homeassistant.helpers import llm

    if is_own_api(msg["api"]):
        return {"refused": "own_api"}
    try:
        instance = await llm.async_get_api(
            hass, msg["api"], llm_context(hass, msg["ha_mcp_context"])
        )
        if msg["read_only"] and any(
            tool.name == msg["tool"] and not tool.annotations.read_only
            for tool in instance.tools
        ):
            return {"refused": "read_only"}
        result = await instance.async_call_tool(
            llm.ToolInput(tool_name=msg["tool"], tool_args=msg["args"])
        )
    except Exception as err:
        # Another integration's code: its failure is the tool's answer.
        _LOGGER.warning(
            "LLM API %s tool %s raised", msg["api"], msg["tool"], exc_info=True
        )
        return {"raised": _raised(err)}
    return {"result": {"data": result.data, "error": result.error}}


def _prepared_result(
    hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
) -> dict[str, Any]:
    return result


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) rows websocket_api registers: one per
    Core tool, each with ``search`` as the tool's arguments, and a tool of any
    LLM API with ``args``."""

    async def call_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        return {"result": await _call_llm_tool(hass, msg)}

    return [
        *(_command_spec(vol, name, tool) for name, tool in _TOOL_COMMANDS.items()),
        (
            {
                vol.Required("type"): WS_LLM_TOOL_CALL,
                vol.Required("api"): str,
                vol.Required("tool"): str,
                vol.Required("args"): dict,
                vol.Optional("read_only", default=False): bool,
            },
            _prepared_result,
            call_prep,
        ),
    ]


def _command_spec(vol: Any, name: str, tool: str) -> tuple[dict[Any, Any], Any, Any]:
    async def prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        ok, answer = await call_core_tool(
            hass, msg["ha_mcp_context"], tool, msg["search"]
        )
        return {"result": {"ok": ok, "answer" if ok else "error": answer}}

    return (
        {vol.Required("type"): f"ha_mcp_tools/{name}", vol.Required("search"): dict},
        _prepared_result,
        prep,
    )
