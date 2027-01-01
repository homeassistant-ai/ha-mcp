"""The tools of the LLM APIs registered in Home Assistant, for ``ha_call_assist``.

Core has no WebSocket or REST command that calls a tool of an LLM API. The
``ha_mcp_tools`` component lists the APIs (``llm_tools``) and calls a tool in
process as the connection's user (``llm_tool_call``): the arguments reach the
tool as given and Core's result comes back whole.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, NoReturn

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from ..read_only import ASSIST_ALLOWED, is_read_only, read_only_error_response
from .backup_access import (
    core_tool_limits,
    guard_snapshot_route,
    refuse_held_core_tool,
    snapshot_route_refusal,
)
from .component_advice import raise_component_unusable
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
    raise_malformed_reply,
)
from .config_entry_flow import COMPONENT_DOMAIN, is_component_domain
from .core_contract import available, llm_tools
from .helpers import raise_tool_error
from .integration_ws_commands import raise_unanswered
from .script_sequence_run import _PAYLOAD_KEYS
from .util_helpers import (
    WsRefusal,
    component_service_refusal,
    credential_refusal,
    refuse_redacted_values,
)

_CALL = "ha_mcp_tools/llm_tool_call"
_CORE_TOOLS = "ha_mcp_tools/core_tools"
_LISTING = "ha_call_assist() lists the LLM APIs"


def _own(api: str) -> str:
    """An API the bridge leaves out: its tools are this server's own."""
    return f"LLM API {api!r}, which serves ha-mcp's own tools,"


def _own_actions(value: Any) -> Iterator[str]:
    """The ``ha_mcp_tools`` actions named anywhere in a tool's arguments."""
    if isinstance(value, str):
        domain, dot, _ = value.partition(".")
        if dot and is_component_domain(domain):
            yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _own_actions(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _own_actions(item)


def _run_actions(node: Any) -> Iterator[str]:
    """The actions a tool's arguments ask it to run, as run_sequence reads
    them: one an action only passes on as data is not run."""
    # Sandbox code can send a tuple, which reaches Core as a list.
    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _run_actions(item)
    elif isinstance(node, dict):
        for key, value in node.items():
            if key in _PAYLOAD_KEYS:
                continue
            if key in ("action", "service", "service_template") and isinstance(
                value, str
            ):
                yield value
            else:
                yield from _run_actions(value)


def _tools_of(api: str) -> str:
    return (
        f"ha_call_assist(llm_api='{api}') lists its tools, and with "
        "tool=<name> returns one tool's schema"
    )


def _not_listed(what: str, context: dict[str, Any], look: str = _LISTING) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"{what} is not listed",
            context=context,
            suggestions=[look],
        )
    )


def llm_tool_refusal(name: str) -> WsRefusal:
    """Why no call reaches a tool the component marks ``refused``."""
    return credential_refusal(f"LLM API tool {name!r}")


def _refuse_credentials(name: str, context: dict[str, Any]) -> NoReturn:
    refusal = llm_tool_refusal(name)
    raise_tool_error(
        create_error_response(
            ErrorCode.SERVICE_CALL_FAILED,
            refusal.message,
            context=context,
            suggestions=refusal.suggestions,
        )
    )


async def name_llm_apis(client: Any) -> dict[str, str]:
    """The registered APIs as ``{id: name}``, read from Core's registry without
    building an instance of any."""
    apis = available(await llm_tools(client, build=False))["apis"]
    return {api["id"]: api["name"] for api in apis}


async def describe_llm_api(client: Any, api: str, tool: str | None) -> dict[str, Any]:
    """An API's instructions and its tools by name and title, or one tool as
    Core describes it, with the parameter schema a model gets."""
    context = {"llm_api": api, "tool": tool}
    only = {"api": api} if tool is None else {"api": api, "tool": tool}
    rows = available(await llm_tools(client, **only))["apis"]
    if not rows:
        _not_listed(_own(api), context)
    row = rows[0]
    if "error" in row:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                row["error"],
                context=context,
                suggestions=[_LISTING] if tool is None else [_tools_of(api), _LISTING],
            )
        )
    if tool is None:
        # Every tool's description and schema at once is hundreds of kilobytes
        # for an API of two hundred tools.
        tools = row.pop("tools")
        row["tools"] = {
            entry["name"]: entry["title"] for entry in tools if "refused" not in entry
        }
    else:
        if any("refused" in entry for entry in row["tools"]):
            _refuse_credentials(tool, context)
        del row["api_prompt"]
    return {"success": True, "llm_api": row}


def with_backup_limits(frame: dict[str, Any]) -> dict[str, Any]:
    """A raw frame for a component command that calls a tool its sender names,
    with the limits the backup settings give, whatever limits it came with."""
    if frame.get("type") in {_CALL, _CORE_TOOLS}:
        return {**frame, **core_tool_limits()}
    return frame


_TEMPLATED_STEP = (
    "ws_send sends an execute_script frame only with a literal action name such "
    "as 'light.turn_on' in each step, not a template."
)


def held_action_refusal(frame: dict[str, Any]) -> str | None:
    """The refusal, as text, of an action a raw frame has Core run, through a
    tool or as a script step: one of the component's own services, or one the
    backup controls hold. ``call_llm_tool`` and run_sequence refuse the same
    actions for their tools."""
    kind = frame.get("type")
    if kind in (_CALL, _CORE_TOOLS):
        run = frame.get("args" if kind == _CALL else "calls")
        # Anywhere in a tool's arguments, as ``call_llm_tool`` reads them.
        named = [*_own_actions(run), *_run_actions(run)]
    else:
        run = frame.get("sequence") if kind == "execute_script" else None
        # Only what a step runs: its data is passed on, as run_sequence reads it.
        named = [*_run_actions(run)]
        # Core resolves a templated name when the step runs, after these checks.
        if any("{" in action for action in named):
            return _TEMPLATED_STEP
    for action in named:
        domain, _, service = action.partition(".")
        if is_component_domain(domain):
            return component_service_refusal(f"services/{COMPONENT_DOMAIN}")
        if refusal := snapshot_route_refusal(domain=domain, service=service):
            return refusal
    return None


async def call_llm_tool(
    client: Any,
    api: str,
    tool: str,
    data: dict[str, Any],
    timeout: float | None,
) -> dict[str, Any]:
    """Call a tool with ``data`` as its arguments and return Core's result."""
    context = {"llm_api": api, "tool": tool}
    # A tool that calls actions, such as Core's own, is not a way around the
    # reserved domain that ha_call_service and run_sequence refuse.
    if named := sorted(set(_own_actions(data))):
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                f"An LLM API tool cannot run 'ha_mcp_tools' actions ({', '.join(named)}); "
                "use the dedicated ha-mcp tools.",
                context=context,
            )
        )
    # Nor around the backup controls both hold a backup or restore action to.
    for action in _run_actions(data):
        domain, _, service = action.partition(".")
        guard_snapshot_route(domain=domain, service=service)
    refuse_redacted_values(data, context)
    caps = await get_component_caps(client, strict=True)
    if not component_supports(caps):
        raise_component_unusable(caps, "an LLM API tool cannot be called")
    message: dict[str, Any] = {
        "type": _CALL,
        "api": api,
        "tool": tool,
        "args": data,
        "read_only": is_read_only(),
        # Core's own backup tools name no action for the loop above to hold.
        **core_tool_limits(),
    }
    if timeout is not None:
        message["_wait_timeout"] = timeout
    try:
        answer = await client.run_ws_command(message)
    except HomeAssistantCommandNotSent:
        raise
    except HomeAssistantCommandError as refusal:
        if is_unknown_command(refusal):
            invalidate_caps(client)
        component_failed(_CALL, f"refused: {refusal}", refusal)
        raise_component_unusable(caps, "an LLM API tool cannot be called")
    except HomeAssistantConnectionError as lost:
        raise_unanswered(
            f"{api}/{tool}",
            lost,
            read=False,
            context=context,
            hint=(
                "A tool that answers only once its work is done may need a longer "
                "timeout=<seconds> on a later call"
            ),
        )
    return _answer(answer, api, tool, context)


def _answer(
    answer: Any, api: str, tool: str, context: dict[str, Any]
) -> dict[str, Any]:
    """The tool's result, or the error for what the bridge says happened."""
    match answer:
        case {"result": {"data": data, "error": False}}:
            return {"success": True, "llm_api": api, "tool": tool, "result": data}
        case {"result": {"data": data}}:
            # The tool's own words, which most give under ``error``.
            said = data.get("error")
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    said if isinstance(said, str) else json.dumps(data),
                    context={**context, "result": data},
                    suggestions=[_tools_of(api)],
                )
            )
        case {"raised": {"error": kind, **rest}}:
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    str(rest.get("error_text", kind)),
                    context={**context, "ha_error": kind},
                    suggestions=[_tools_of(api), _LISTING],
                )
            )
        case {"refused": "credentials"}:
            _refuse_credentials(tool, context)
        case {"refused": "read_only"}:
            raise_tool_error(
                read_only_error_response(
                    "ha_call_assist",
                    blocked_operation=f"llm_api={api!r}, tool={tool!r}, which "
                    "Home Assistant does not annotate as read-only",
                    allowed=ASSIST_ALLOWED,
                )
            )
        case {"refused": "own_api"}:
            _not_listed(_own(api), context)
        case {"refused": "integration" | "integration_read_only" as reason}:
            refuse_held_core_tool(reason)
    raise_malformed_reply(_CALL, "answered without a result", context=context)
