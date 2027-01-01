"""``ha_call_assist``: the tools Home Assistant gives assistants.

Without ``llm_api`` the component runs one of Assist's device control tools
(``websocket_api/assist_control.py``): the tools, their fields, their targets
and their errors are Core's, and this module sends the call and words the
reply. With it, any tool of an LLM API runs through ``llm_api_tools``.
"""

from __future__ import annotations

import json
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
from ..errors import ErrorCode, create_error_response
from ..read_only import require_write_access
from ..strict_bps import BestPracticeKeyParam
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
from .llm_api_tools import call_llm_tool, describe_llm_api, name_llm_apis
from .response_helpers import compact_service_result, warn_ignored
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
    "Automations, scripts and scenes, and groups with one in them, are not found "
    "here: run those with ha_config_set_automation, ha_config_set_script and "
    "ha_config_set_scene, a group with ha_call_service"
)
_NOT_EXPOSED = (
    "Only entities exposed to Assist can be controlled here: ha_set_entity("
    "expose_to=...) exposes one, and ha_call_service acts on any entity"
)


_OTHER_SERVICES = (
    "ha_list_services(domain=...) lists what an entity's type can do, for "
    "ha_call_service"
)


def _message(reply: dict[str, Any]) -> str:
    """Home Assistant's own words for what went wrong."""
    if problems := reply.get("problems"):
        return "; ".join(problems)
    failed = reply.get("failed") or {}
    reasons = "; ".join(f"{entity_id}: {why}" for entity_id, why in failed.items())
    if (raised := reply.get("raised")) is None:
        return reasons
    message = str(raised.get("error_text", raised["error"]))
    reason = raised.get("cause") or reasons
    return f"{message}: {reason}" if reason else message


def _suggestions(
    tool_name: str, data: dict[str, Any], reply: dict[str, Any]
) -> list[str]:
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
    if unread := reply.get("unread"):
        return [
            f"{field} takes {json.dumps(schema)}, as the listing has it, and got "
            "another type"
            for field, schema in unread.items()
        ]
    raised = reply.get("raised") or {}
    reason = raised.get("no_match_reason")
    if not reply["refused"]:
        return [
            "It may have acted on part of its target: check with ha_get_state",
            "ha_get_logs(source='error_log') has the error Home Assistant logged",
        ]
    if reply.get("failed"):
        return [_OTHER_SERVICES]
    if raised.get("entities"):
        return ["Name one of ha_error.entities by its ID"]
    if reason == "ASSISTANT":
        return [_NOT_EXPOSED]
    if reason:
        return ["ha_search finds an entity's ID, name, area and state", _OWN_TOOLS]
    if "name" in data:
        return ["ha_get_state shows what the entity supports, such as its modes"]
    return [_LISTING]


def _raise_failed(
    tool_name: str, reply: dict[str, Any], context: dict[str, Any]
) -> NoReturn:
    """Core's refusal of the call, or why nothing it targets was controlled."""
    refused = reply.get("refused", True)
    named = {
        "raised": "ha_error",
        "result": "result",
        "offered": "offered_tools",
        "failed": "failed",
    }
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_FAILED if refused else ErrorCode.SERVICE_CALL_FAILED,
            _message(reply),
            context={
                **context,
                **{key: reply[was] for was, key in named.items() if reply.get(was)},
            },
            suggestions=_suggestions(tool_name, context["data"], reply),
        )
    )


async def ask_component(client: HomeAssistantClient, **params: Any) -> dict[str, Any]:
    """The component's reply. A connection lost after sending raises
    ``HomeAssistantConnectionError``: the call may have run."""
    reply = None
    if await component_serves(client):
        try:
            reply = await client.run_ws_command({"type": _COMMAND, **params})
        except HomeAssistantCommandError as refusal:
            if is_unknown_command(refusal):
                invalidate_caps(client)
            component_failed(_COMMAND, f"refused: {refusal}", refusal)
    if reply is None:
        raise_component_unusable(
            await get_component_caps(client),
            "Home Assistant's Assist tools cannot be called",
        )
    if not isinstance(reply, dict):
        raise_malformed_reply(_COMMAND, "answered without a result")
    return reply


class CallAssistTools:
    """``ha_call_assist``."""

    def __init__(self, client: HomeAssistantClient) -> None:
        self._client = client

    async def _describe(self) -> dict[str, Any]:
        from ..visibility.enforcement import enforced_matcher

        matcher = await enforced_matcher(self._client, _TOOL)
        reply = await ask_component(
            self._client, hidden=sorted(matcher.hidden) if matcher else []
        )
        return {
            "success": True,
            "tools": reply["described"],
            "llm_apis": await name_llm_apis(self._client),
        }

    async def _llm(
        self,
        api: str,
        tool_name: str | None,
        data: dict[str, Any] | None,
        timeout: float | None,
    ) -> dict[str, Any]:
        """Call an LLM API's tool with its data; without data, describe."""
        if data is None:
            return await describe_llm_api(self._client, api, tool_name)
        # Core refuses data without a tool as a tool it does not have.
        return await call_llm_tool(self._client, api, tool_name or "", data, timeout)

    async def _call(
        self, tool_name: str, data: dict[str, Any], wait: bool
    ) -> dict[str, Any]:
        from ..visibility.enforcement import enforced_matcher, scrub_records

        context = {"tool": tool_name, "data": data}
        matcher = await enforced_matcher(self._client, _TOOL)
        reply = await ask_component(
            self._client,
            tool=tool_name,
            args=data,
            confirm=wait,
            timeout=CONFIRMATION_TIMEOUT_S,
            service_states=SERVICE_TO_STATE,
            hidden=sorted(matcher.hidden) if matcher else [],
        )
        # Core counts an area as done though nothing in it was controlled.
        if "raised" in reply or (reply["failed"] and not reply["states"]):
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
        return out

    @tool(
        name=_TOOL,
        tags={"Service & Device Control"},
        annotations=write_hints(
            # open_world: an LLM API can hold the tools of a remote MCP server.
            "Control Devices and Call Assistant Tools",
            destructive=True,
            idempotent=False,
            open_world=True,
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
                    "'light__HassLightSet', or with llm_api a tool of that "
                    "API. Omit it to list the Assist tools with their fields "
                    "and the LLM APIs."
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
                    "e.g. ['light']). With llm_api: the tool's arguments, {} "
                    "for a tool without any."
                ),
            ),
        ] = None,
        llm_api: Annotated[
            str | None,
            Field(
                description=(
                    "An LLM API registered in Home Assistant, by the id the "
                    "listing gives it (Core's 'assist' and 'homeassistant', or "
                    "an integration's own). Alone: the instructions the API "
                    "gives a model (api_prompt) and its tools' names and "
                    "titles. With tool: the tool's description, annotations "
                    "and parameter schema. With tool and data: call the tool."
                ),
            ),
        ] = None,
        wait: Annotated[
            bool,
            Field(
                description=(
                    "Wait up to 10 seconds for the entities to report back. "
                    "Those that did not are listed in unconfirmed: read them "
                    "before repeating the call. The states show what was set. "
                    "With false, a device that fails after the reply is not "
                    "reported either. Not used with llm_api."
                ),
            ),
        ] = True,
        timeout: Annotated[
            float | None,
            Field(
                description=(
                    "Seconds to wait for an LLM API tool's answer (default 30). "
                    "Used only with llm_api."
                ),
                ge=1,
                le=600,
            ),
        ] = None,
        # BestPracticeKey (#3517): consumed by StrictBpsMiddleware, never read
        # here — see strict_bps.py for the declaration contract.
        BestPracticeKey: BestPracticeKeyParam = None,
    ) -> dict[str, Any]:
        """Call one of Home Assistant's own Assist tools to control devices: turn on or off, open or close, lock or unlock, press a button, set a position or stop, and set lights, climate, fans, humidifiers, media players, vacuums and lawn mowers. With llm_api, call any tool Home Assistant or an integration gives assistants.

        Not for running or changing automations, scripts and scenes
        (ha_config_set_automation, ha_config_set_script,
        ha_config_set_scene): Home Assistant is not shown those here, nor a
        group with one in it, so it does not find one that is named and leaves
        one in an area out.
        Not for a service no Assist tool covers, or for an entity that is not
        exposed to Assist (ha_call_service).
        Not for ha-mcp's own tools, which are called directly.

        Use it for everyday device control. Home Assistant matches the target,
        validates the fields and answers with its own result; states holds each
        entity it acted on as it is afterwards, and failed why one could not be
        controlled. The tools and their fields come from the running Home
        Assistant, which offers a device type's tools while an entity of that
        type is exposed to Assist.

        With llm_api it reaches the tools an LLM API hands a conversation
        agent, with no agent set up: Core's Assist and Home Assistant APIs, an
        integration's own (KNX's, or a custom integration's such as Spook's)
        and those of MCP servers added to Home Assistant. Read the API's
        api_prompt before its first call; the tool runs as this server's Home
        Assistant user and its result comes back whole.
        ha_list_services(catalog="llm_tools") searches the tools of every API.

        Caveats: without 'name', 'area' or 'floor' a call can act on every
        exposed entity of the tool's device type, or of the given 'domain', and
        Home Assistant takes a blank field as one not given. In Read Only
        Mode only the LLM API tools Home Assistant annotates read_only are
        called. Tools that manage users, sessions or tokens are refused. Needs the ha_mcp_tools
        component.

        Examples:
        - ha_call_assist()
        - ha_call_assist(tool="intent__HassTurnOn", data={"name": "light.kitchen"})
        - ha_call_assist(tool="intent__HassTurnOff", data={"area": "Kitchen", "domain": ["light"]})
        - ha_call_assist(tool="light__HassLightSet", data={"name": "light.desk", "brightness": 40})
        - ha_call_assist(tool="climate__HassClimateSetTemperature", data={"name": "climate.hall", "temperature": 21})
        - ha_call_assist(llm_api="homeassistant")
        - ha_call_assist(llm_api="homeassistant", tool="homeassistant__render_template")
        - ha_call_assist(llm_api="homeassistant", tool="homeassistant__render_template", data={"template": "{{ now() }}"})
        """
        try:
            if llm_api is not None:
                out = await self._llm(llm_api, tool, data, timeout)
                warn_ignored(out, [] if wait else ["wait"], "not used with llm_api")
                return out
            if tool is None and data is None:
                out = await self._describe()
            else:
                require_write_access(_TOOL)
                out = await self._call(tool or "", data or {}, wait)
            unused = [] if timeout is None else ["timeout"]
            warn_ignored(out, unused, "used only with llm_api")
            return out
        except ToolError:
            raise
        except HomeAssistantCommandNotSent as error:
            exception_to_structured_error(error, context={"tool": tool})
        except HomeAssistantConnectionError as lost:
            if llm_api is not None:
                # A call that may have run is answered where it is sent.
                exception_to_structured_error(
                    lost, context={"llm_api": llm_api, "tool": tool}
                )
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
