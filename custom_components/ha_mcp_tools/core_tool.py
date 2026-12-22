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
WS_INTEGRATION_SEARCH = "ha_mcp_tools/integration_search"
CAPABILITY = "integration_search"
WS_LLM_TOOL_CALL = "ha_mcp_tools/llm_tool_call"
# Also: llm_tools takes ``api``, ``tool`` and ``build`` and returns ``api_prompt``.
LLM_TOOL_CALL_CAPABILITY = "llm_tool_call"
WS_CALL_ACTION = "ha_mcp_tools/call_action"
CALL_ACTION_CAPABILITY = "call_action"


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
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    try:
        api = await llm.async_get_api(
            hass, llm.LLM_API_HOME_ASSISTANT, llm_context(hass, context)
        )
        result = await api.async_call_tool(
            llm.ToolInput(tool_name=tool, tool_args=args)
        )
    except (HomeAssistantError, probatio.Invalid) as err:
        return False, _raised(err)
    except Exception as err:
        _LOGGER.warning("Core tool %s raised", tool, exc_info=True)
        return False, _raised(err)
    return not (result.error or "error" in result.data), dict(result.data)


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


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) rows websocket_api registers:
    ``config__search_integrations`` with ``search`` as its arguments, and a
    tool of any LLM API with ``args``."""

    async def search_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        ok, answer = await call_core_tool(
            hass, msg["ha_mcp_context"], "config__search_integrations", msg["search"]
        )
        return {"result": {"ok": ok, "answer" if ok else "error": answer}}

    async def call_prep(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        return {"result": await _call_llm_tool(hass, msg)}

    async def call_action_prep(
        hass: HomeAssistant, msg: dict[str, Any]
    ) -> dict[str, Any]:
        from .websocket_api.call_service import _refuse_reserved_domain

        domain, _, _ = msg["action"].partition(".")
        _refuse_reserved_domain(domain)
        args: dict[str, Any] = {"action": msg["action"]}
        for key in ("target", "data"):
            if key in msg:
                args[key] = msg[key]
        context = msg["ha_mcp_context"]
        ok, answer = await call_core_tool(
            hass, context, "homeassistant__call_action", args
        )
        return {"result": {"ok": ok, "answer": answer, "context_id": context.id}}

    def prepared_result(
        hass: HomeAssistant, msg: dict[str, Any], *, result: dict[str, Any]
    ) -> dict[str, Any]:
        return result

    return [
        (
            {
                vol.Required("type"): WS_INTEGRATION_SEARCH,
                vol.Required("search"): dict,
            },
            prepared_result,
            search_prep,
        ),
        (
            {
                vol.Required("type"): WS_LLM_TOOL_CALL,
                vol.Required("api"): str,
                vol.Required("tool"): str,
                vol.Required("args"): dict,
                vol.Optional("read_only", default=False): bool,
            },
            prepared_result,
            call_prep,
        ),
        (
            {
                vol.Required("type"): WS_CALL_ACTION,
                vol.Required("action"): str,
                vol.Optional("target"): dict,
                vol.Optional("data"): dict,
            },
            prepared_result,
            call_action_prep,
        ),
    ]
