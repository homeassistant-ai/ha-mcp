"""Assist management tool: ``ha_manage_pipeline``.

Sends the WebSocket commands and services of the integrations behind the Voice
assistants panel (``_Integration``) over the integration command bridge that
``ha_manage_radio`` uses, and lists the commands with Core's schemas. Only
``assist_pipeline/run`` takes its own path: Core stops a run when its
subscription is released, so the tool holds it until the run ends. The tools
of Core's LLM APIs, which Core serves over no command, are listed and called
through the component (``llm_api_tools``).
"""

from __future__ import annotations

import asyncio
from functools import partial
from typing import Annotated, Any, Literal, NoReturn, get_args

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool
from ha_mcp._vendor.websockets.exceptions import WebSocketException

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import HomeAssistantWebSocketClient, get_websocket_client
from ..client.websocket_collect import MAX_COLLECTED_EVENTS
from ..errors import ErrorCode, create_error_response
from ..read_only import PIPELINE_READS
from ..strict_bps import BestPracticeKeyParam
from .coercion import JSON_STRING_COERCION
from .core_contract import command_payload
from .core_refusals import raise_core_refusal
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import (
    list_ws_commands,
    raise_unanswered,
    send_integration_command,
)
from .llm_api_tools import call_llm_tool, describe_llm_api, name_llm_apis
from .tool_hints import write_hints

#: The integrations whose commands and services the tool sends. ``cloud`` holds
#: the panel's Alexa and Google Assistant settings.
_Integration = Literal[
    "assist_pipeline",
    "assist_satellite",
    "conversation",
    "stt",
    "tts",
    "wake_word",
    "timer_list",
    "wyoming",
    "cloud",
]
_ASSIST_DOMAINS: tuple[str, ...] = get_args(_Integration)
_RUN = "assist_pipeline/run"
_DELETE = "assist_pipeline/pipeline/delete"

#: The longest wait for a run to end (HA-MCP's bound, for an agent Core cannot
#: cancel at its own run timeout); the timeout Field's maximum.
RUN_WAIT_MAX_S = 600


def _domain(command: str) -> str:
    """The integration a command or service belongs to."""
    return command.split("/" if "/" in command else ".", 1)[0]


def _unlisted(domains: list[str], llm_apis: bool, reason: str) -> str:
    """What one cause left out of the listing."""
    subjects = [f"{', '.join(domains)} commands"] if domains else []
    if llm_apis:
        subjects.append("the LLM APIs")
    return f"{' and '.join(subjects)} not listed: {reason}"


def _failed_target_warnings(answer: Any) -> list[str]:
    """A warning when a conversation answer carries failed targets: Core raises
    only when no target succeeded, so the answer otherwise reads as a success."""
    try:
        failed = answer["response"]["data"]["failed"]
    except KeyError, TypeError:
        return []
    return [f"{len(failed)} target(s) failed: see data.failed"] if failed else []


def _command_warnings(command: str, answer: Any) -> list[str]:
    """The same for a command's answer; a service's is under its own key."""
    if "/" not in command and isinstance(answer, dict):
        answer = answer.get("response")
    return _failed_target_warnings(answer)


def _run_warnings(events: list[dict[str, Any]]) -> list[str]:
    """What a run's events say went wrong, which the run itself outlives."""
    warnings: list[str] = []
    for event in events:
        data = event.get("data") or {}
        if event.get("type") == "error":
            warnings.append(f"{data.get('code')}: {data.get('message')}")
        warnings += _failed_target_warnings(data.get("intent_output"))
    return warnings


def _left_out(dropped: int) -> str:
    """Where the events are that :func:`_kept_events` left out."""
    return (
        f"{dropped} events in the middle of the run were left out; Home "
        "Assistant's debug record of the run has them"
    )


def _unanswered(lost: Exception, context: dict[str, Any]) -> NoReturn:
    """A run that was or may have been sent and did not end with an answer."""
    hint = "Check that Home Assistant and the pipeline's conversation agent answer"
    if dropped := context.get("events_dropped"):
        hint += f". {_left_out(dropped)}"
    raise_unanswered(
        _RUN,
        lost,
        read=False,
        context=context,
        hint=hint,
    )


def _kept_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """The run's events to return: its first and its last ones. A streaming agent
    sends one per piece of text, mostly between its tool calls and the answer."""
    half = MAX_COLLECTED_EVENTS // 2
    dropped = len(events) - 2 * half
    if dropped <= 0:
        return {"events": events}
    return {"events": events[:half] + events[-half:], "events_dropped": dropped}


class AssistPipelineTools:
    """``ha_manage_pipeline``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _list(self, integration: str | None) -> dict[str, Any]:
        """One integration's commands with Core's request schemas, or the names of
        every integration's."""
        commands: dict[str, Any] = {}
        warnings: list[str] = []
        unlisted: dict[str, list[str]] = {}  # by reason, mostly the same for all
        for domain in (integration,) if integration else _ASSIST_DOMAINS:
            listing = await list_ws_commands(self._client, domain)
            if listing["status"] != "available":
                unlisted.setdefault(listing["reason"], []).append(domain)
            elif integration:
                commands[domain] = listing["commands"]
                warnings += listing["warnings"]
            else:
                commands[domain] = [row["command"] for row in listing["commands"]]
        out: dict[str, Any] = {"success": True, "commands": commands}
        apis_reason = None
        if not integration:
            apis = await name_llm_apis(self._client)
            if apis["status"] == "available":
                out["llm_apis"] = apis["apis"]
            else:
                # What left the commands unlisted left the APIs unlisted too.
                apis_reason = next(iter(unlisted), apis["reason"])
                unlisted.setdefault(apis_reason, [])
        warnings += [
            _unlisted(domains, reason == apis_reason, reason)
            for reason, domains in unlisted.items()
        ]
        if warnings:
            out["warnings"] = warnings
        return out

    async def _where_to_look(self, refused: str) -> list[str]:
        """Where the caller finds what a call Core refused needs: the reads Core
        has registered for its integration and the listing of its commands or
        services, or why there is none."""
        domain = _domain(refused)
        listing = await list_ws_commands(self._client, domain)
        if listing["status"] != "available":
            return [listing["reason"]]
        registered = {row["command"] for row in listing["commands"]}
        reads = sorted(registered & PIPELINE_READS - {refused})
        return [
            *([f"Look it up with {', '.join(reads)}"] if reads else []),
            f"ha_manage_pipeline(integration='{domain}') lists the commands"
            if "/" in refused
            else f"ha_list_services(domain='{domain}') lists the services",
        ]

    async def _run(
        self, data: dict[str, Any], wait: float, context: dict[str, Any]
    ) -> dict[str, Any]:
        """Run a pipeline and return the events Core sends until it ends."""
        data = command_payload(_RUN, data)
        del data["type"]
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            subscription, queue = await ws.subscribe_command(_RUN, **data)
        except HomeAssistantCommandError as exc:
            raise_core_refusal(
                "Failed to run Assist pipeline",
                exc,
                context,
                suggestions=await self._where_to_look(_RUN),
            )
        except HomeAssistantCommandNotSent:
            raise  # provably never sent, so nothing ran
        # A failing send may have delivered the command, a close after it
        # loses the answer, and Core starts a run once it acknowledged it.
        except TimeoutError:
            _unanswered(
                TimeoutError("sending the run or its acknowledgement timed out"),
                context,
            )
        except (HomeAssistantConnectionError, OSError, WebSocketException) as exc:
            _unanswered(exc, context)
        try:
            events, complete = await self._read_run(ws, queue, wait, context)
        finally:
            await ws.release_subscription(subscription)
        out = {"success": True, "ws_command": _RUN, **_kept_events(events)}
        warnings = _run_warnings(events)
        if not complete:
            warnings.append(
                "Home Assistant stopped answering as the run ended: an event it "
                "sent after that is missing here"
            )
        if dropped := out.get("events_dropped"):
            warnings.append(_left_out(dropped))
        if warnings:
            out["warnings"] = warnings
        return out

    @staticmethod
    async def _read_run(
        ws: HomeAssistantWebSocketClient,
        queue: asyncio.Queue[dict[str, Any]],
        wait: float,
        context: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], bool]:
        """A run's events until it ends, and whether Core still answered then."""
        events: list[dict[str, Any]] = []
        try:
            async with asyncio.timeout(wait):
                while not events or events[-1].get("type") != "run-end":
                    events.append((await queue.get())["event"])
        except asyncio.QueueShutDown:
            _unanswered(
                HomeAssistantConnectionError("the connection closed mid-run"),
                {**context, **_kept_events(events)},
            )
        except TimeoutError:
            _unanswered(
                TimeoutError(
                    f"the run did not end within {wait:g} s (timeout, at most "
                    f"{RUN_WAIT_MAX_S}); Core was asked to cancel it, but its agent "
                    "may go on"
                ),
                {**context, **_kept_events(events)},
            )
        # Core reports a run it timed out only after the run's end; what it sent
        # by then arrives before its answer to a ping.
        complete = await ws.ping()
        while not queue.empty():
            events.append(queue.get_nowait()["event"])
        return events, complete

    async def _llm(
        self,
        api: str,
        tool: str | None,
        data: dict[str, Any] | None,
        timeout: float | None,
    ) -> dict[str, Any]:
        """Call an LLM API's tool with its data; without either, describe."""
        if tool is None or data is None:
            return await describe_llm_api(self._client, api, tool)
        return await call_llm_tool(self._client, api, tool, data, timeout)

    async def _pipeline_before_delete(
        self, data: dict[str, Any], context: dict[str, Any]
    ) -> Any:
        """The pipeline as stored, read before a delete: Core cannot restore it."""
        if "pipeline_id" not in data:
            return None  # Core refuses the delete's schema
        command = "assist_pipeline/pipeline/get"
        try:
            stored = await self._client.run_ws_command(
                {"type": command, "pipeline_id": data["pipeline_id"]}
            )
        except HomeAssistantCommandError as refusal:
            raise_core_refusal(
                f"{command} failed, so the delete was not sent",
                refusal,
                context,
                suggestions=await self._where_to_look(command),
            )
        return stored

    @tool(
        name="ha_manage_pipeline",
        tags={"Assist"},
        # conversation/process and runs answer with whatever the conversation
        # agent says, and that agent can be a cloud LLM.
        annotations=write_hints(
            "Manage Assist",
            destructive=True,
            idempotent=False,
            open_world=True,
        ),
    )
    @log_tool_usage
    async def ha_manage_pipeline(
        self,
        command: Annotated[
            str | None,
            Field(
                description=(
                    "An Assist integration's WebSocket command (a slash, e.g. "
                    "'tts/engine/voices') or service (a dot, e.g. "
                    "'timer_list.create_timer'; ha_list_services lists them). "
                    "With llm_api: a tool of that API. Omit to list the "
                    "commands."
                ),
                default=None,
            ),
        ] = None,
        integration: Annotated[
            _Integration | None,
            Field(
                description=(
                    "Without a command: list this integration's commands with "
                    "their request schemas. Omit to list only the names, of "
                    "every integration, and the LLM APIs."
                ),
                default=None,
            ),
        ] = None,
        llm_api: Annotated[
            str | None,
            Field(
                description=(
                    "An LLM API registered in Home Assistant, by the id the "
                    "listing gives it (Core's 'assist' and 'homeassistant', or "
                    "an integration's own); command then names one of its "
                    "tools. Alone: the instructions the API gives a model "
                    "(api_prompt) and its tools' names and titles. With "
                    "command: the tool's description, annotations and "
                    "parameter schema. With command and data: call the tool."
                ),
                default=None,
            ),
        ] = None,
        data: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "The command's fields as its schema in the listing names "
                    "them, a service's service data, or an LLM API tool's "
                    "arguments ({} for a tool without any). A command's data "
                    "may not hold 'id', 'type' or keys starting with '_'."
                ),
                default=None,
            ),
        ] = None,
        listen: Annotated[
            float,
            Field(
                description=(
                    "Seconds to keep collecting a subscription's events after "
                    "its answer, e.g. for 'timer_list/item/subscribe'. Events "
                    "sent before the answer are always returned. Without "
                    "effect on a service, a run or an LLM API tool."
                ),
                default=0,
                ge=0,
                le=600,
            ),
        ] = 0,
        timeout: Annotated[
            float | None,
            Field(
                description=(
                    "Seconds to wait for the answer (default 30); for "
                    "'assist_pipeline/run', for the run to end (default 600), "
                    "after which Core is asked to cancel it."
                ),
                default=None,
                ge=1,
                le=RUN_WAIT_MAX_S,
            ),
        ] = None,
        # BestPracticeKey (#3517): consumed by StrictBpsMiddleware, never read
        # here — see strict_bps.py for the declaration contract.
        BestPracticeKey: BestPracticeKeyParam = None,
    ) -> dict[str, Any]:
        """Manage Assist through its integrations' own WebSocket commands and services, and call the tools of the LLM APIs registered in Home Assistant: pipelines, conversation agents, speech engines, satellites, timer lists, and the tools integrations give assistants.

        Not for exposing entities to voice assistants (ha_get_entity,
        ha_set_entity), not for acting on an entity directly
        (ha_call_service), and not for ha-mcp's own tools, which are called
        directly.

        Use it to read and change pipelines, list what their fields accept
        (agents, engines, voices, wake words), read the debug record of past
        runs, configure satellites and the voice assistants of Home Assistant
        Cloud, run a sentence through a pipeline ('assist_pipeline/run',
        collected until the run ends) or straight to an agent
        ('conversation/process'), test what the built-in agent matches
        ('conversation/agent/homeassistant/debug'), and read and change timers.
        Core validates each call against the command's schema and answers with
        its own result and error text. With llm_api it reaches the tools an
        LLM API hands a conversation agent, with no agent set up: Core's
        Assist and Home Assistant APIs, an integration's own (KNX's, or a
        custom integration's such as Spook's) and those of MCP servers added
        to Home Assistant. Read the API's api_prompt before its first call; the
        tool runs as this server's Home Assistant user and its result comes
        back whole. ha_list_services(catalog="llm_tools") searches the tools
        of every API. The listing and the LLM APIs need the ha_mcp_tools
        component.

        Caveats: assist_pipeline/run and conversation/process execute what the
        sentence matches. The tool sends no audio. The cloud commands also
        cover remote access, webhooks and the cloud account, not only voice. A
        pipeline delete returns the pipeline as stored (deleted_pipeline;
        pipeline_before_delete on an error). An LLM API tool does what its
        annotations say (command without data); in Read Only Mode only
        those Home Assistant annotates read_only are called.

        Examples:
        - ha_manage_pipeline(integration="tts")
        - ha_manage_pipeline(command="assist_pipeline/pipeline/list")
        - ha_manage_pipeline(command="assist_pipeline/run", data={"start_stage": "intent", "end_stage": "intent", "input": {"text": "turn on the kitchen light"}, "pipeline": "<id>"})
        - ha_manage_pipeline(command="conversation/process", data={"text": "what time is it", "device_id": "<satellite device>"})
        - ha_manage_pipeline(command="timer_list.create_timer", data={"entity_id": "timer_list.kitchen", "duration": "00:05:00"})
        - ha_manage_pipeline(llm_api="homeassistant")
        - ha_manage_pipeline(llm_api="homeassistant", command="homeassistant__render_template")
        - ha_manage_pipeline(llm_api="homeassistant", command="homeassistant__render_template", data={"template": "{{ now() }}"})
        """
        context: dict[str, Any] = {"command": command}
        try:
            if llm_api is not None:
                return await self._llm(llm_api, command, data, timeout)
            payload = data or {}
            if command is not None and _domain(command) not in _ASSIST_DOMAINS:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        "ha_manage_pipeline takes the commands and services of "
                        f"{', '.join(_ASSIST_DOMAINS)}",
                        context=context,
                        suggestions=[
                            "ha_manage_pipeline() lists the commands",
                            "ha_list_services(domain=...) lists the services",
                        ],
                    )
                )
            if command is None:
                return await self._list(integration)
            if command == _RUN:
                return await self._run(payload, timeout or RUN_WAIT_MAX_S, context)
            deleted = (
                await self._pipeline_before_delete(payload, context)
                if command == _DELETE
                else None
            )
            if deleted is not None:
                # Under its own name: a delete Core refuses deleted nothing.
                context["pipeline_before_delete"] = deleted
            out = await send_integration_command(
                self._client,
                command,
                payload,
                listen=listen,
                timeout=timeout,
                context=context,
                where_to_look=partial(self._where_to_look, command),
            )
            if deleted is not None:
                out["deleted_pipeline"] = deleted
            if warnings := _command_warnings(command, out["result"]):
                out.setdefault("warnings", []).extend(warnings)
            return out
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            # exception_to_structured_error owns logging and always raises.
            exception_to_structured_error(e, context=context)
            return None


def register_assist_pipeline_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register the Assist management tool (auto-discovered by the registry)."""
    register_tool_methods(mcp, AssistPipelineTools(client))
