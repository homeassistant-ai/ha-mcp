"""LLM API tools, called in process as a WebSocket command's user.

Core's own belong to its Home Assistant LLM API, which needs no ``mcp_server``
entry and no conversation agent; ``llm_tool_call`` reaches the tools of every
other API registered in Core the same way. Arguments go to the tool unchecked
and its answer comes back whole: the tool's own schema is what validates a call.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand
from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant
    from homeassistant.helpers import llm

_LOGGER = logging.getLogger(__name__)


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


async def _integration_search(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    ok, answer = await call_core_tool(
        hass, msg["ha_mcp_context"], "config__search_integrations", msg["search"]
    )
    return {"ok": ok, "answer" if ok else "error": answer}


def _target_entity_ids(msg: dict[str, Any]) -> list[str]:
    """The entity ids the call names, for the target-state fallback."""
    target = msg.get("target")
    raw = target.get("entity_id") if isinstance(target, dict) else None
    if raw is None:
        data = msg.get("data")
        raw = data.get("entity_id") if isinstance(data, dict) else None
    if isinstance(raw, str):
        raw = raw.split(",")
    if isinstance(raw, list):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    return []


async def _call_action(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Call Core's ``homeassistant__call_action`` tool as the command's user."""
    from homeassistant.const import EVENT_STATE_CHANGED
    from homeassistant.core import callback

    from .websocket_api.call_service import _refuse_reserved_domain

    domain, _, _ = msg["action"].partition(".")
    _refuse_reserved_domain(domain)
    args: dict[str, Any] = {"action": msg["action"]}
    for key in ("target", "data"):
        if key in msg:
            args[key] = msg[key]
    context = msg["ha_mcp_context"]
    changed: list[Any] = []

    @callback
    def _record(event: Any) -> None:
        if event.context == context and (state := event.data["new_state"]):
            changed.append(state)

    unsub = hass.bus.async_listen(EVENT_STATE_CHANGED, _record)
    try:
        ok, answer = await call_core_tool(
            hass, context, "homeassistant__call_action", args
        )
    except Exception as err:
        # The service raised something Core's tool did not catch: report it as
        # the call's error, the way Call Service reports a failed handler.
        _LOGGER.warning("Core call_action raised", exc_info=True)
        ok, answer = False, _raised(err)
    finally:
        unsub()
    states = list(changed)
    for entity_id in _target_entity_ids(msg):
        post = hass.states.get(entity_id)
        if post is not None and not any(post is state for state in states):
            states.append(post)
    changed_states = [
        state.as_dict() for state in states if callable(getattr(state, "as_dict", None))
    ]
    return {
        "ok": ok,
        "answer": answer,
        "context_id": context.id,
        "changed_states": changed_states,
    }


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="integration_search",
        schema={
            vol.Required("search"): dict,
        },
        handler=_integration_search,
    ),
    ComponentCommand(
        name="llm_tool_call",
        schema={
            vol.Required("api"): str,
            vol.Required("tool"): str,
            vol.Required("args"): dict,
            vol.Optional("read_only", default=False): bool,
        },
        handler=_call_llm_tool,
    ),
    ComponentCommand(
        name="call_action",
        schema={
            vol.Required("action"): str,
            vol.Optional("target"): dict,
            vol.Optional("data"): dict,
        },
        handler=_call_action,
    ),
)
