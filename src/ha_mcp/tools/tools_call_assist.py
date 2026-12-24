"""``ha_call_assist``: device control through Home Assistant's Assist tools.

The component runs the tool (``websocket_api/assist_control.py``): the tools,
their fields, their targets and their errors are Core's. This module sends the
call and words the reply.
"""

from __future__ import annotations

from typing import Annotated, Any, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import (
    ErrorCode,
    create_entity_not_found_error,
    create_error_response,
)
from ..read_only import require_write_access
from .coercion import JSON_STRING_COERCION
from .component_advice import raise_component_unusable
from .component_api import (
    component_failed,
    component_serves,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
    raise_malformed_reply,
)
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import raise_unanswered
from .response_helpers import compact_service_result
from .tool_hints import write_hints
from .tools_service import CONFIRMATION_TIMEOUT_S
from .util_helpers import SERVICE_TO_STATE

_TOOL = "ha_call_assist"
_COMMAND = "ha_mcp_tools/assist_control"
_LISTING = (
    "ha_call_assist() lists the tools with their fields. Home Assistant offers a "
    "device type's tools while an entity of that type is exposed to Assist"
)
_OWN_TOOLS = (
    "left_out holds automations, scripts and scenes, and groups with one in "
    "them: run those with ha_config_set_automation, ha_config_set_script and "
    "ha_config_set_scene, a group with ha_call_service"
)
_NOT_EXPOSED = (
    "Only entities exposed to Assist can be controlled here: ha_set_entity("
    "expose_to=...) exposes one, and ha_call_service acts on any entity"
)


def _message(reply: dict[str, Any]) -> str:
    """Home Assistant's own words for what went wrong."""
    if problems := reply.get("problems"):
        return "; ".join(problems)
    raised = reply["raised"]
    message = str(raised.get("error_text", raised["error"]))
    return f"{message}: {cause}" if (cause := raised.get("cause")) else message


def _suggestions(tool_name: str, reply: dict[str, Any]) -> list[str]:
    """What to do about a call that failed."""
    if "offered" in reply:
        return [_LISTING]
    if "fields" in reply:
        return [
            (
                f"{tool_name} takes {', '.join(reply['fields'])}; an entity ID goes in "
                "'name'"
            )
        ]
    suggestions = [_OWN_TOOLS] if reply["left_out"] else []
    reason = reply["raised"].get("no_match_reason")
    if not reply["refused"]:
        suggestions += [
            "It may have acted on part of its target: check with ha_get_state",
            "ha_get_logs(source='error_log') has the error Home Assistant logged",
        ]
    elif reply["raised"].get("entities"):
        suggestions.append("Name one of ha_error.entities by its ID")
    elif reason == "ASSISTANT":
        suggestions.append(_NOT_EXPOSED)
    elif reason:
        suggestions.append("ha_search finds an entity's ID, name, area and state")
    return suggestions or [_LISTING]


def _raise_failed(
    tool_name: str, reply: dict[str, Any], context: dict[str, Any]
) -> NoReturn:
    """Core's refusal of the call, or what running it raised."""
    refused = reply.get("refused", True)
    named = {"offered": "offered_tools", "left_out": "left_out", "failed": "failed"}
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED if refused else ErrorCode.SERVICE_CALL_FAILED,
            _message(reply),
            context={
                **context,
                "ha_error": reply["raised"],
                **{key: reply[was] for was, key in named.items() if reply.get(was)},
            },
            suggestions=_suggestions(tool_name, reply),
        )
    )


def _raise_withheld(
    data: dict[str, Any], why: dict[str, list[str]], context: dict[str, Any]
) -> NoReturn:
    """ha-mcp's own refusal, never worded as Home Assistant's."""
    given = {key: value for key, value in why.items() if value}
    if not given and "name" in data:
        # A hidden entity, or a name that reads as the ID of none.
        raise_tool_error(create_entity_not_found_error(data["name"]))
    suggestions = []
    if blank := given.get("blank_fields"):
        suggestions.append(
            f"Fill in or leave out {', '.join(blank)}: Home Assistant drops a blank "
            "field, and the call could then act on more than was meant"
        )
    if "entities" in given:
        suggestions.append("Name one of entities by its ID")
    if "left_out" in given:
        suggestions.append(_OWN_TOOLS)
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED,
            "ha-mcp did not send this call to Home Assistant",
            context={**context, **given},
            suggestions=suggestions
            or ["The target holds no entity that this tool can act on"],
        )
    )


class CallAssistTools:
    """``ha_call_assist``."""

    def __init__(self, client: HomeAssistantClient) -> None:
        self._client = client

    async def _ask(self, **params: Any) -> dict[str, Any]:
        """The component's reply. A connection lost after sending raises
        ``HomeAssistantConnectionError``: the call may have run."""
        reply = None
        if await component_serves(self._client):
            try:
                reply = await self._client.run_ws_command({"type": _COMMAND, **params})
            except HomeAssistantCommandError as refusal:
                if is_unknown_command(refusal):
                    invalidate_caps(self._client)
                component_failed(_COMMAND, f"refused: {refusal}", refusal)
        if reply is None:
            raise_component_unusable(
                await get_component_caps(self._client),
                "Home Assistant's Assist tools cannot be called",
            )
        if not isinstance(reply, dict):
            raise_malformed_reply(_COMMAND, "answered without a result")
        return reply

    async def _describe(self) -> dict[str, Any]:
        reply = await self._ask()
        return {"success": True, "tools": reply["described"]}

    async def _call(
        self, tool_name: str, data: dict[str, Any], wait: bool
    ) -> dict[str, Any]:
        from ..visibility.enforcement import enforced_matcher, scrub_records

        context = {"tool": tool_name, "data": data}
        matcher = await enforced_matcher(self._client, _TOOL)
        reply = await self._ask(
            tool=tool_name,
            args=data,
            confirm=wait,
            timeout=CONFIRMATION_TIMEOUT_S,
            service_states=SERVICE_TO_STATE,
            hidden=sorted(matcher.hidden) if matcher else [],
        )
        if "withheld" in reply:
            _raise_withheld(data, reply["withheld"], context)
        if "raised" in reply:
            _raise_failed(tool_name, reply, context)
        states = scrub_records(reply["states"], matcher) if matcher else reply["states"]
        out: dict[str, Any] = {
            "success": True,
            "tool": tool_name,
            "result": reply["result"],
            "states": compact_service_result(states, None),
            "context_id": reply["context_id"],
        }
        incomplete = {k: reply[k] for k in ("unconfirmed", "failed") if reply[k]}
        if incomplete:
            out |= {"partial": True, **incomplete}
        if reply["left_out"]:
            out["left_out"] = reply["left_out"]
        return out

    @tool(
        name=_TOOL,
        tags={"Service & Device Control"},
        annotations=write_hints(
            "Control Devices", destructive=True, idempotent=False, open_world=False
        ),
    )
    @log_tool_usage
    async def ha_call_assist(
        self,
        tool: Annotated[
            str | None,
            Field(
                description=(
                    "The Assist tool to call, e.g. 'intent__HassTurnOn' or "
                    "'light__HassLightSet'. Omit it to list the tools with "
                    "their fields."
                ),
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The tool's fields as the listing gives them. Most take a "
                    "target: 'name' (one entity's ID, preferred, or its name or "
                    "alias), 'area' or 'floor', narrowed by 'domain' (a list, "
                    "e.g. ['light'])."
                ),
            ),
        ] = None,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "Wait up to 10 seconds for the entities to report the change. "
                    "Those that did not are listed in unconfirmed."
                ),
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Call one of Home Assistant's own Assist tools to control devices: turn on or off, open or close, lock or unlock, press a button, set a position or stop, and set lights, climate, fans, humidifiers, media players, vacuums and lawn mowers.

        Not for running or changing automations, scripts and scenes
        (ha_config_set_automation, ha_config_set_script,
        ha_config_set_scene): one that a target or a group holds is not acted
        on and comes back in left_out.
        Not for a service no Assist tool covers, or for an entity that is not
        exposed to Assist (ha_call_service).

        Use it for everyday device control. Home Assistant matches the target,
        validates the fields and answers with its own result; states holds each
        entity it acted on as it is afterwards, and failed why one could not be
        controlled. The tools and
        their fields come from the running Home Assistant, which offers a device
        type's tools while an entity of that type is exposed to Assist.

        Caveats: without 'name', 'area' or 'floor' a call can act on every
        exposed entity in the home. Needs the ha_mcp_tools component.

        Examples:
        - ha_call_assist()
        - ha_call_assist(tool="intent__HassTurnOn", data={"name": "light.kitchen"})
        - ha_call_assist(tool="intent__HassTurnOff", data={"area": "Kitchen", "domain": ["light"]})
        - ha_call_assist(tool="light__HassLightSet", data={"name": "light.desk", "brightness": 40})
        - ha_call_assist(tool="climate__HassClimateSetTemperature", data={"name": "climate.hall", "temperature": 21})
        """
        require_write_access(_TOOL)
        try:
            if tool is None and data is None:
                return await self._describe()
            return await self._call(tool or "", data or {}, wait)
        except ToolError:
            raise
        except HomeAssistantCommandNotSent as error:
            exception_to_structured_error(error, context={"tool": tool})
        except HomeAssistantConnectionError as lost:
            raise_unanswered(
                tool or _TOOL,
                lost,
                read=tool is None and data is None,
                context={"tool": tool, "data": data},
                hint="Read the targets with ha_get_state",
            )
        raise AssertionError  # unreachable: both handlers raise


def register_call_assist_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the Assist control tool (auto-discovered by the registry)."""
    register_tool_methods(mcp, CallAssistTools(client))
