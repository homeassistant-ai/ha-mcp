"""Assist management tool: ``ha_manage_pipeline``.

Sends the WebSocket commands and services of the integrations behind the Voice
assistants panel (``_Integration``) over the integration command bridge that
``ha_manage_radio`` uses, and lists them with Core's request schemas. Only
``assist_pipeline/run`` takes its own path: Core stops a run when its
subscription is released, so the tool holds it until the run ends.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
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
from ..client.websocket_client import get_websocket_client
from ..client.websocket_collect import MAX_COLLECTED_EVENTS
from ..errors import ErrorCode, create_error_response
from ..read_only import PIPELINE_READS
from .coercion import JSON_STRING_COERCION
from .component_api import (
    ask_component,
    component_failed,
    component_probe_auth_kind,
    component_unusable_warning,
    get_component_caps,
)
from .core_contract import transport_keys
from .helpers import (
    exception_to_structured_error,
    extract_tool_error_message,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
)
from .integration_ws_commands import (
    list_ws_commands,
    raise_unanswered,
    send_integration_command,
    ws_read,
)
from .tool_hints import write_hints
from .util_helpers import redacted_values_refusal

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
#: How long to wait for Core's error event after a run ended with a stage
#: unfinished: Core reports its own run timeout after run-end.
RUN_GRACE_S = 5

_MAY_HAVE_ACTED = (
    "The agent may have acted on the sentence already: check before sending it again."
)
_NEW_CONVERSATION = "Omit conversation_id to start a new conversation."
_LONGER_WAIT = "A slow conversation agent needs a longer wait: pass timeout=<seconds>"
_LONGEST_WAIT = (
    "Check that the conversation agent answers: the run had the longest wait."
)
_WITHOUT_CONTRACT = (
    "every piece of streamed text is returned, and a run that starts at a stage "
    "waiting for audio, which this tool cannot send, is not refused"
)
# A send that failed or a connection that closed: waiting longer would not help.
_CONNECTION = "Check that Home Assistant answers before running it again."

#: What the caller can do about each code Core ends a run with.
_RUN_HINTS = {
    "timeout": _MAY_HAVE_ACTED,
    # Core ends the run this way when an exception other than a HomeAssistantError
    # escapes the agent, even after a tool call.
    "intent-failed": _MAY_HAVE_ACTED,
    "intent-not-supported": (
        "Set the pipeline's conversation_engine to an agent Home Assistant has."
    ),
    # Both arise only when continuing a conversation.
    "intent-agent-not-found": _NEW_CONVERSATION,
    "intent-unauthorized": _NEW_CONVERSATION,
    "intent-busy": (
        "The conversation is answering another sentence: send this one once "
        "that finishes, or omit conversation_id."
    ),
}


def _domain(command: str) -> str:
    """The integration a command or service belongs to."""
    return command.split("/" if "/" in command else ".", 1)[0]


def _refuse_unusable_input(
    command: str | None,
    data: dict[str, Any],
    listen: float,
    timeout: float | None,
    integration: str | None,
    audio_start_stages: Sequence[str],
) -> None:
    """Refuse, all at once and before the command is sent, parameters the call
    would ignore and data it cannot carry."""
    problems: dict[str, str] = {}  # each with what to do about it
    if command is None:
        given = {"data": data, "listen": listen, "timeout": timeout}
        if ignored := [name for name, value in given.items() if value]:
            problems[f"{', '.join(ignored)} given without a command"] = (
                "Pass command=... to send one, or only integration=... to list them."
            )
    else:
        if integration:
            problems["integration only narrows the listing"] = "Omit integration."
        is_run, is_service = command == _RUN, "/" not in command
        if listen and (is_run or is_service):
            problems[
                f"listen has no effect on {command}: a run returns its events "
                "until it ends, a service returns its response"
            ] = "Omit listen."
        # A service's data is a field of its own and cannot replace the envelope.
        if not is_service and transport_keys(data):
            problems[
                "id, type and keys starting with '_' are reserved WebSocket "
                "transport fields"
            ] = "Leave those keys out of data; command names the type."
        if refusal := redacted_values_refusal(data):
            problems[refusal.message] = " ".join(refusal.suggestions)
        if data.get("start_stage") in audio_start_stages:
            problems[
                f"start_stage {data['start_stage']!r} waits for audio, which "
                "this tool cannot send"
            ] = (
                "Start at 'intent' with input={'text': ...}, or at 'tts' to "
                "speak a text."
            )
    if problems:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "; ".join(problems),
                context={"command": command},
                suggestions=list(problems.values()),
            )
        )


def _response_warnings(response: Any) -> list[str]:
    """Warnings on a conversation response (Core's ``IntentResponse.as_dict``)
    that its speech does not carry: failed targets and failed handling."""
    if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
        return []
    data = response["data"]
    warnings: list[str] = []
    # Core raises only when no target succeeded, so a partial failure keeps
    # response_type 'action_done' and the intent's ordinary speech.
    if failed := data.get("failed"):
        targets = ", ".join(
            str(target.get("id") or target.get("name") or "unknown target")
            for target in failed
            if isinstance(target, dict)
        )
        warnings.append(
            f"{len(failed)} target(s) the intent resolved failed"
            + (f": {targets}" if targets else "")
            + ". See data.failed in the response."
        )
    code = data.get("code") if response.get("response_type") == "error" else None
    if code == "failed_to_handle":
        warnings.append(
            f"Assist matched the intent but handling it failed. {_MAY_HAVE_ACTED}"
        )
    elif code == "unknown":
        # An agent raising a HomeAssistantError (even after a tool call), or a
        # local intent handler raising unexpectedly.
        warnings.append(
            "Home Assistant reported an unknown error; the speech carries what "
            f"it reported. {_MAY_HAVE_ACTED}"
        )
    return warnings


def _unanswered(lost: Exception, context: dict[str, Any], hint: str) -> NoReturn:
    """A run that was or may have been sent and did not end with an answer."""
    raise_unanswered(_RUN, lost, read=False, context=context, hint=hint)


def _run_concluded(events: list[dict[str, Any]]) -> bool:
    """Whether Core said how the run went: an error, or the end of everything it
    started. An answer without speech usually starts no tts stage."""
    kinds = {str(event.get("type")) for event in events}
    return "error" in kinds or all(
        f"{kind.removesuffix('-start')}-end" in kinds
        for kind in kinds
        if kind.endswith("-start")
    )


def _is_streamed_text(event: dict[str, Any], text_fields: list[str]) -> bool:
    """Whether an event holds only a piece of the text a streaming agent writes,
    not a tool call, a tool's result or the start of a message."""
    delta = (event.get("data") or {}).get("chat_log_delta")
    return isinstance(delta, dict) and delta.keys() <= set(text_fields)


def _kept_events(
    events: list[dict[str, Any]], text_fields: list[str]
) -> dict[str, Any]:
    """The run's events to return: all but the oldest pieces of streamed text past
    ``MAX_COLLECTED_EVENTS``. Core's debug record of the run keeps them all."""
    pieces = [
        n for n, event in enumerate(events) if _is_streamed_text(event, text_fields)
    ]
    oldest = set(pieces[:-MAX_COLLECTED_EVENTS])
    if not oldest:
        return {"events": events}
    return {
        "events": [event for n, event in enumerate(events) if n not in oldest],
        "progress_events_dropped": len(oldest),
    }


def _agent_was_asked(events: list[dict[str, Any]]) -> bool:
    """Whether the run reached the conversation agent."""
    return any(event.get("type") == "intent-start" for event in events)


def _run_warnings(events: list[dict[str, Any]]) -> list[str]:
    """Hints for the run's error events, warnings on its conversation answer,
    and a run that ended with a stage unfinished."""
    warnings: list[str] = []
    agent_was_asked = _agent_was_asked(events)
    if not _run_concluded(events):
        # As when a task the agent awaits (its request to an LLM) is cancelled.
        warnings.append(
            "The run ended without finishing the stage it was in and without an error"
            + (f". {_MAY_HAVE_ACTED}" if agent_was_asked else "")
        )
    for event in events:
        data = event.get("data") or {}
        if event.get("type") == "error":
            hint = _RUN_HINTS.get(data.get("code") or "")
            if hint == _MAY_HAVE_ACTED and not agent_was_asked:
                hint = None
            warnings.append(
                f"The run ended with error {data.get('code')!r}: {data.get('message')}"
                + (f". {hint}" if hint else "")
            )
        elif event.get("type") == "intent-end":
            warnings += _response_warnings(
                (data.get("intent_output") or {}).get("response")
            )
    return warnings


class AssistPipelineTools:
    """``ha_manage_pipeline``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _list(self, integration: str | None) -> dict[str, Any]:
        """One integration's commands with Core's request schemas and its
        services with Core's descriptions, or the names of every integration's."""
        commands: dict[str, Any] = {}
        services: dict[str, Any] = {}
        rows = await ws_read(self._client, {"type": "get_services"}) or {}
        warnings: list[str] = []
        unlisted: dict[str, list[str]] = {}  # by reason, mostly the same for all
        for domain in (integration,) if integration else _ASSIST_DOMAINS:
            if domain in rows:
                services[domain] = rows[domain] if integration else list(rows[domain])
            listing = await list_ws_commands(self._client, domain)
            if listing["status"] != "available":
                unlisted.setdefault(listing["reason"], []).append(domain)
                continue
            if listed := listing["commands"]:
                commands[domain] = (
                    listed if integration else [row["command"] for row in listed]
                )
            if integration:
                warnings += listing["warnings"]
                if not (listed or services):
                    warnings.append(
                        f"Home Assistant has no {domain} commands or services: "
                        "the integration is not loaded"
                    )
        out = {"success": True, "commands": commands, "services": services}
        warnings += [
            f"{', '.join(domains)} commands not listed: {reason}"
            for reason, domains in unlisted.items()
        ]
        if warnings:
            out["warnings"] = warnings
        return out

    async def _where_to_look(self, refused: str, *domains: str) -> list[str]:
        """Where the caller finds what a call Core refused needs: the reads Core
        has registered for each integration (not its subscriptions, which wait
        for changes), and the integration's listing; or why there is none."""
        suggestions = []
        for domain in domains:
            listing = await list_ws_commands(self._client, domain)
            if listing["status"] != "available":
                suggestions.append(listing["reason"])
                continue
            reads = [
                name
                for row in listing["commands"]
                if (name := row["command"]) in PIPELINE_READS
                and name != refused
                and "subscribe" not in name
            ]
            suggestions.append(
                (f"Look it up with {', '.join(reads)}. " if reads else "")
                + f"ha_manage_pipeline(integration='{domain}') lists the "
                "commands and services with their schemas."
            )
        return list(dict.fromkeys(suggestions))

    async def _where_to_look_for(
        self, command: str, data: dict[str, Any], code: ErrorCode
    ) -> list[str]:
        """``_where_to_look`` in the command's own integration, and where entities
        are found for one that takes an entity: first when Core did not find it."""
        suggestions = await self._where_to_look(command, _domain(command))
        if "entity_id" in data:
            first = code is ErrorCode.RESOURCE_NOT_FOUND
            suggestions.insert(
                0 if first else len(suggestions), "ha_search finds entities."
            )
        return suggestions

    async def _run_contract(self) -> dict[str, Any]:
        """The start stages that wait for audio and the fields of streamed text,
        as Core's own code has them; none without the component, with a warning."""
        try:
            try:
                contract = await ask_component(self._client, "assist_run")
            except HomeAssistantConnectionError as exc:
                not_sent = HomeAssistantConnectionError(
                    f"ha_mcp_tools/assist_run got no answer ({exc}), so the run "
                    "was not sent"
                )
                not_sent.__cause__ = exc  # carries whether it timed out
                component_failed(
                    "ha_mcp_tools/assist_run", f"not answered: {exc!r}", not_sent
                )
                contract = None
            if contract is not None:
                return contract
            warning = component_unusable_warning(
                await get_component_caps(self._client), _WITHOUT_CONTRACT
            )
        except ToolError as refused:
            # The component serves administrators only; Core runs a pipeline for
            # every user.
            if component_probe_auth_kind(self._client) != "permission":
                raise
            warning = f"{extract_tool_error_message(refused)}, so {_WITHOUT_CONTRACT}."
        return {"audio_start_stages": [], "text_fields": [], "warning": warning}

    async def _run(
        self,
        data: dict[str, Any],
        timeout: float | None,
        context: dict[str, Any],
        contract: dict[str, Any],
    ) -> dict[str, Any]:
        """Run a pipeline and return the events Core sends until it ends."""
        text_fields = contract["text_fields"]
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            subscription, queue = await ws.subscribe_command(_RUN, **data)
        except HomeAssistantCommandError as exc:
            # Core refuses a run it cannot start with a pipeline error code. The
            # codes of these two stages begin with the stage's name; their
            # engines are another integration's.
            code = exc.code or ""
            engines = {"intent": ("conversation",), "tts": ("tts",)}.get(
                code.partition("-")[0], ()
            )
            raise_core_refusal(
                "Failed to run Assist pipeline",
                {"error": str(exc), **exc.refusal_fields()},
                context,
                suggestions=[
                    *([_RUN_HINTS[code]] if code in _RUN_HINTS else []),
                    *await self._where_to_look(_RUN, "assist_pipeline", *engines),
                ],
            )
        except HomeAssistantCommandNotSent:
            raise  # provably never sent, so nothing ran
        # A failing send may have delivered the command, a close after it
        # loses the answer, and Core starts a run once it acknowledged it.
        except TimeoutError:
            _unanswered(
                TimeoutError("sending the run or its acknowledgement timed out"),
                context,
                _CONNECTION,
            )
        except (HomeAssistantConnectionError, OSError, WebSocketException) as exc:
            _unanswered(exc, context, _CONNECTION)
        try:
            events = await self._read_run(
                queue, timeout or RUN_WAIT_MAX_S, context, text_fields
            )
        finally:
            await ws.release_subscription(subscription)
        out: dict[str, Any] = {
            "success": True,
            "ws_command": _RUN,
            "result": None,
            **_kept_events(events, text_fields),
        }
        warnings = _run_warnings(events)
        if "warning" in contract and (
            len(events) > MAX_COLLECTED_EVENTS
            or (warnings and not _agent_was_asked(events))
        ):
            warnings.append(contract["warning"])
        if warnings:
            out["warnings"] = warnings
        return out

    @staticmethod
    async def _read_run(
        queue: asyncio.Queue[dict[str, Any]],
        wait: float,
        context: dict[str, Any],
        text_fields: list[str],
    ) -> list[dict[str, Any]]:
        """Collect a run's events until run-end, and Core's error event after it
        when the run ended with a stage unfinished."""
        events: list[dict[str, Any]] = []
        ended = False
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    message = await queue.get()
            except asyncio.QueueShutDown:
                if ended:
                    return events
                _unanswered(
                    HomeAssistantConnectionError("the connection closed mid-run"),
                    {**context, **_kept_events(events, text_fields)},
                    _CONNECTION,
                )
            except TimeoutError:
                if ended:
                    return events
                _unanswered(
                    TimeoutError(
                        f"the run did not end within {wait:g} s; Core was asked to "
                        "cancel it, but its agent may go on"
                    ),
                    {**context, **_kept_events(events, text_fields)},
                    _LONGER_WAIT if wait < RUN_WAIT_MAX_S else _LONGEST_WAIT,
                )
            event = message.get("event") or {}
            events.append(event)
            if event.get("type") == "run-end":
                ended = True
                deadline = loop.time() + RUN_GRACE_S
            if ended and _run_concluded(events):
                return events

    async def _pipeline_before_delete(
        self, data: dict[str, Any], context: dict[str, Any]
    ) -> Any:
        """The pipeline as stored, read before a delete: Core cannot restore it."""
        if "pipeline_id" not in data:
            return None  # Core refuses the delete's schema
        command = "assist_pipeline/pipeline/get"
        read = await self._client.send_websocket_message(
            {"type": command, "pipeline_id": data["pipeline_id"]}
        )
        if not read.get("success"):
            raise_core_refusal(
                f"{command} failed, so the delete was not sent",
                read,
                context,
                suggestions=await self._where_to_look(command, "assist_pipeline"),
            )
        return read.get("result")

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
                    "'timer_list.create_timer'). Omit to list the commands "
                    "and services."
                ),
                default=None,
            ),
        ] = None,
        integration: Annotated[
            _Integration | None,
            Field(
                description=(
                    "Without a command: list this integration's commands with "
                    "their request schemas and its services with their fields. "
                    "Omit to list only the names, of every integration. "
                    "'wyoming' holds the local voice services."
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
                    "them, or a service's service data. A command's data may "
                    "not hold 'id', 'type' or keys starting with '_'."
                ),
                default=None,
            ),
        ] = None,
        listen: Annotated[
            float,
            Field(
                description=(
                    "Seconds to keep collecting a subscription's events after "
                    "its answer, e.g. for 'conversation/chat_log/subscribe' or "
                    "'timer_list/item/subscribe'. Events sent before the answer "
                    "are always returned."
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
                    "after which Core is asked to cancel it. Core's own run "
                    "timeout goes in data."
                ),
                default=None,
                ge=1,
                le=RUN_WAIT_MAX_S,
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Manage Assist through its integrations' own WebSocket commands and services: pipelines, conversation agents, speech engines, satellites and timer lists.

        Not for exposing entities to voice assistants (ha_get_entity,
        ha_set_entity), and not for acting on an entity directly
        (ha_call_service).

        Use it to read, create, update, delete and prefer pipelines, list
        what their fields accept (languages, agents, engines, voices, wake
        words), read the debug record of past runs, list Assist devices and
        configure satellites, read and change the Alexa and Google Assistant
        settings of Home Assistant Cloud ('cloud/alexa/entities',
        'cloud/google_assistant/entities/update', 'cloud/update_prefs'; they
        need a cloud login), run a sentence through a pipeline
        ('assist_pipeline/run', collected until the run ends) or straight to
        an agent ('conversation/process'), test what the built-in agent
        matches without acting ('conversation/agent/homeassistant/debug'),
        and read and change timers ('timer_list/item/list',
        'timer_list.<service>'). Core validates each call against the
        command's schema and answers with its own result and error text; the
        listing needs the ha_mcp_tools component for the commands.

        Caveats: the cloud commands also cover remote access, webhooks and the
        cloud account, not only voice. assist_pipeline/run and
        conversation/process execute what the sentence matches, and their
        warnings name failed targets. A pipeline update takes pipeline_id and
        the whole pipeline. A delete returns the pipeline as stored
        (deleted_pipeline; pipeline_before_delete on an error). A re-create
        takes it without its id and gives it a new ID; satellites set to it
        fall back to the preferred pipeline and are not set back. Core refuses
        to delete the preferred pipeline. Pipeline changes, past runs, devices,
        satellite wake-word settings and tests, custom sentences, chat logs and
        the cloud's settings need a Home Assistant administrator.

        Examples:
        - ha_manage_pipeline(integration="tts")
        - ha_manage_pipeline(command="assist_pipeline/pipeline/list")
        - ha_manage_pipeline(command="assist_pipeline/run", data={"start_stage": "intent", "end_stage": "intent", "input": {"text": "turn on the kitchen light"}, "pipeline": "<id>"})
        - ha_manage_pipeline(command="conversation/process", data={"text": "what time is it", "device_id": "<satellite device>"})
        - ha_manage_pipeline(command="timer_list.create_timer", data={"entity_id": "timer_list.kitchen", "duration": "00:05:00"})
        """
        context = {"command": command}
        try:
            payload = data or {}
            if command is not None and _domain(command) not in _ASSIST_DOMAINS:
                forms = ", ".join(
                    f"'{d}/...', '{d}.<service>'" for d in _ASSIST_DOMAINS
                )
                raise_tool_error(
                    create_error_response(
                        ErrorCode.VALIDATION_INVALID_PARAMETER,
                        f"ha_manage_pipeline takes the commands and services of "
                        f"Assist's integrations: {forms}",
                        context=context,
                        suggestions=["List them with ha_manage_pipeline()"],
                    )
                )
            contract = await self._run_contract() if command == _RUN else {}
            _refuse_unusable_input(
                command,
                payload,
                listen,
                timeout,
                integration,
                contract.get("audio_start_stages", ()),
            )
            if command is None:
                return await self._list(integration)
            if command == _RUN:
                return await self._run(payload, timeout, context, contract)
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
                where_to_look=lambda code: self._where_to_look_for(
                    command, payload, code
                ),
            )
            if deleted is not None:
                out["deleted_pipeline"] = deleted
            if command == "conversation/process" and isinstance(out["result"], dict):
                if warnings := _response_warnings(out["result"].get("response")):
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
