"""LLM API tools, called in process as a WebSocket command's user.

Core's own belong to its Home Assistant LLM API, which needs no ``mcp_server``
entry and no conversation agent; ``llm_tool_call`` reaches the tools of every
other API registered in Core the same way. Arguments go to the tool unchecked
and its answer comes back whole: the tool's own schema is what validates a call.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)
# The tools of Core's user, session and token administration. A pattern, so
# that one Core adds later under such a name is refused too; a Core release
# with new auth or config tools is checked against it.
_CREDENTIAL_TOOL = re.compile(
    r"(?:^|__)(?:auth|config)__\w*(?:user|token|password|credential)", re.IGNORECASE
)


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


def manages_credentials(tool: llm.Tool) -> bool:
    """Whether HA-MCP refuses ``tool``, judged by the name its integration gave
    it: a merged API and Core's MCP client put their own in front."""
    from homeassistant.helpers import llm

    while isinstance(tool, llm.NamespacedTool):
        tool = tool.tool
    return _CREDENTIAL_TOOL.search(tool.name) is not None


def held_back(tools: list[llm.Tool], msg: dict[str, Any]) -> str | None:
    """Why the server's own controls leave ``tools`` uncalled. The command
    names the integrations none of whose tools may run (``no_tools_of``) and
    those whose tools may only read (``read_only_tools_of``)."""
    integrations = {tool.integration for tool in tools}
    if integrations.intersection(msg["no_tools_of"]):
        return "integration"
    if integrations.intersection(msg["read_only_tools_of"]) and not all(
        tool.annotations.read_only for tool in tools
    ):
        return "integration_read_only"
    return None


# The keys of ``held_back``, for the commands that call a tool the caller names.
HELD_BACK_SCHEMA: dict[Any, Any] = {
    vol.Optional("no_tools_of", default=list): [str],
    vol.Optional("read_only_tools_of", default=list): [str],
}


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

    Core and the API keep their own admin checks. A tool that manages users or
    their tokens is refused on every route here. ``read_only`` leaves only the
    tools Core annotates as read-only callable, the rule Core's MCP server
    applies. The reply is Core's ``ToolResult`` whole (``result``), what the
    call raised (``raised``), or why it was not made (``refused``).
    """
    import probatio
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import llm

    if is_own_api(msg["api"]):
        return {"refused": "own_api"}
    try:
        instance = await llm.async_get_api(
            hass, msg["api"], llm_context(hass, msg["ha_mcp_context"])
        )
        named = [tool for tool in instance.tools if tool.name == msg["tool"]]
        if any(map(manages_credentials, named)):
            return {"refused": "credentials"}
        if msg["read_only"] and not all(tool.annotations.read_only for tool in named):
            return {"refused": "read_only"}
        if reason := held_back(named, msg):
            return {"refused": reason}
        result = await instance.async_call_tool(
            llm.ToolInput(tool_name=msg["tool"], tool_args=msg["args"])
        )
    except (HomeAssistantError, probatio.Invalid) as err:
        return {"raised": _raised(err)}  # the tool's own refusal
    except Exception as err:
        # Another integration's code: its failure is the tool's answer.
        _LOGGER.warning(
            "LLM API %s tool %s raised", msg["api"], msg["tool"], exc_info=True
        )
        return {"raised": _raised(err)}
    return {"result": {"data": result.data, "error": result.error}}


def _core_search(name: str, tool: str) -> ComponentCommand:
    """The command that runs one of Core's tools with ``search`` as its arguments."""

    async def search(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
        ok, answer = await call_core_tool(
            hass, msg["ha_mcp_context"], tool, msg["search"]
        )
        return {"ok": ok, "answer" if ok else "error": answer}

    return ComponentCommand(
        name=name,
        schema={vol.Required("search"): dict},
        handler=search,
    )


COMMANDS: tuple[ComponentCommand, ...] = (
    _core_search("integration_search", "config__search_integrations"),
    _core_search("name_search", "search__search"),
    ComponentCommand(
        name="llm_tool_call",
        schema={
            vol.Required("api"): str,
            vol.Required("tool"): str,
            vol.Required("args"): dict,
            vol.Optional("read_only", default=False): bool,
            **HELD_BACK_SCHEMA,
        },
        handler=_call_llm_tool,
    ),
)
