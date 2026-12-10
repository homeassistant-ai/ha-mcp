"""
Assist Pipeline Tools for Home Assistant.

This module provides ha_manage_pipeline: reading, creating, updating and
deleting Assist pipelines, listing what a pipeline's fields accept, reading
the debug record of past runs, and running a sentence through a pipeline
(action='process'). Entity exposure to voice assistants is read with
ha_get_entity and set with ha_set_entity.
"""

import asyncio
from typing import Annotated, Any, Literal, NoReturn

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool
from ha_mcp._vendor.websockets.exceptions import WebSocketException

from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client
from ..errors import ErrorCode, create_connection_error, create_error_response
from .coercion import JSON_STRING_COERCION
from .core_contract import command_payload
from .helpers import (
    APPLIED_BUT_UNVERIFIED,
    exception_to_structured_error,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
)
from .tool_hints import write_hints

PipelineAction = Literal[
    "list",
    "get",
    "create",
    "update",
    "delete",
    "set_preferred",
    "options",
    "runs",
    "process",
]

# How long the tool waits for Core's error event once a run has ended without
# an answer: Core reports its own run timeout only after the run-end event.
RUN_GRACE_S = 5
# The wait for a run's answer until run-end: Core's default run timeout (300 s), which
# stops only a cancellable agent, plus the grace; run-end resets it to the grace.
RUN_DEADLINE_S = 300 + RUN_GRACE_S

_FIND_PIPELINE_IDS = (
    "Call ha_manage_pipeline(action='list') first to find pipeline IDs."
)

_MAY_HAVE_ACTED = (
    "The agent may have acted on the sentence already: check before sending it again."
)

_NEW_CONVERSATION = "Omit conversation_id to start a new conversation."

# What the caller can do about each code Core refuses or ends a run with.
_RUN_HINTS = {
    "timeout": _MAY_HAVE_ACTED,
    # Core ends the run this way when an exception other than a HomeAssistantError
    # escapes the agent, even after a tool call (a HomeAssistantError comes back as
    # error_code 'unknown'); a local intent's exceptions become error codes and
    # automations log their own, so those two rarely end the run.
    "intent-failed": _MAY_HAVE_ACTED,
    "pipeline-not-found": _FIND_PIPELINE_IDS,
    "intent-not-supported": (
        "Set the pipeline's conversation_engine with action='update'; "
        "action='options' lists the agents."
    ),
    # Both arise only when continuing a conversation.
    "intent-agent-not-found": _NEW_CONVERSATION,
    "intent-unauthorized": _NEW_CONVERSATION,
    "intent-busy": (
        "The conversation is answering another sentence: send this one once "
        "that finishes, or omit conversation_id."
    ),
}


def _missing(
    action: str, parameter: str, suggestion: str = _FIND_PIPELINE_IDS
) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_MISSING_PARAMETER,
            f"action='{action}' requires {parameter}",
            context={"action": action},
            suggestions=[suggestion],
        )
    )


def _read_the_run(pipeline_id: str | None) -> str:
    return (
        f"Read the run with ha_manage_pipeline(action='runs', "
        f"pipeline_id='{pipeline_id}')."
    )


def _connection_lost(
    message: str, *, timeout: bool = False, **context: str | None
) -> NoReturn:
    """Raise the error for a sentence whose fate the client cannot tell: it may
    not have been sent, or Core may have acted on it."""
    raise_tool_error(
        create_connection_error(
            message,
            timeout=timeout,
            context={**context, "operation": "process"},
            suggestions=[_MAY_HAVE_ACTED],
        )
    )


def _unanswered(
    exc: HomeAssistantConnectionError,
    operation: str,
    suggestion: str,
    context: dict[str, Any],
) -> NoReturn:
    """Raise a write that may have been sent but got no answer: Core may
    have applied it, so a blind retry could repeat it. A command that
    never left the process passes through as it is."""
    if exc.never_sent:
        raise exc
    raise_tool_error(
        create_connection_error(
            f"Home Assistant did not answer the Assist pipeline {operation} "
            f"({exc}); it may have been applied",
            timeout=exc.timed_out,
            context={**context, "status": APPLIED_BUT_UNVERIFIED},
            suggestions=[suggestion],
        )
    )


def _refuse_run(
    result: dict[str, Any],
    pipeline_id: str | None,
    conversation_id: str | None,
    *,
    started: bool,
) -> NoReturn:
    """Raise Core refusing a run (``started=False``) or ending one with an
    error event."""
    hint = _RUN_HINTS.get(result.get("error_code") or "")
    if started:
        suggestions = [hint] if hint else []
        suggestions.append(_read_the_run(pipeline_id))
    else:
        # Core refuses a conversation.* id naming no agent as an unknown error.
        suggestions = [hint or _FIND_PIPELINE_IDS]
    raise_core_refusal(
        "Assist pipeline run failed" if started else "Failed to run Assist pipeline",
        result,
        context={
            "pipeline_id": pipeline_id,
            "conversation_id": conversation_id,
            "operation": "process",
        },
        suggestions=suggestions,
    )


class AssistPipelineTools:
    """Assist pipeline management and sentence processing."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def _send(
        self,
        message: dict[str, Any],
        *,
        operation: str,
        pipeline_id: str | None = None,
        hints: dict[str, str] | None = None,
    ) -> Any:
        """Send one WebSocket command; a refusal keeps Core's code and gets
        the hint ``hints`` gives for that code."""
        result = await self._client.send_websocket_message(message)
        if not result.get("success"):
            hint = (hints or {}).get(result.get("error_code") or "")
            raise_core_refusal(
                f"Failed to {operation}",
                result,
                context={"pipeline_id": pipeline_id, "operation": operation},
                suggestions=[hint] if hint else None,
            )
        return result.get("result")

    async def _get_pipeline(self, pipeline_id: str | None) -> dict[str, Any]:
        """One pipeline, or Core's preferred one when no ID is given."""
        message: dict[str, Any] = {"type": "assist_pipeline/pipeline/get"}
        if pipeline_id is not None:
            message["pipeline_id"] = pipeline_id
        pipeline: dict[str, Any] = await self._send(
            message,
            operation="get Assist pipeline",
            pipeline_id=pipeline_id,
            hints={"not_found": _FIND_PIPELINE_IDS},
        )
        return pipeline

    async def _list(self) -> dict[str, Any]:
        data = await self._send(
            {"type": "assist_pipeline/pipeline/list"},
            operation="list Assist pipelines",
        )
        count = len(data["pipelines"])
        return {
            "success": True,
            "operation": "list",
            "count": count,
            **data,
            "message": f"Found {count} Assist pipeline(s)",
        }

    async def _get(self, pipeline_id: str | None) -> dict[str, Any]:
        pipeline = await self._get_pipeline(pipeline_id)
        return {
            "success": True,
            "operation": "get",
            "pipeline_id": pipeline["id"],
            "pipeline": pipeline,
            "message": f"Found Assist pipeline: {pipeline['name']}",
        }

    async def _set_preferred(self, pipeline_id: str | None) -> dict[str, Any]:
        if pipeline_id is None:
            _missing("set_preferred", "pipeline_id")
        await self._send(
            {
                "type": "assist_pipeline/pipeline/set_preferred",
                "pipeline_id": pipeline_id,
            },
            operation="set the preferred Assist pipeline",
            pipeline_id=pipeline_id,
            hints={"not_found": _FIND_PIPELINE_IDS},
        )
        return {
            "success": True,
            "operation": "set_preferred",
            "pipeline_id": pipeline_id,
            "message": f"Successfully set preferred Assist pipeline: {pipeline_id}",
        }

    async def _write(
        self,
        *,
        action: Literal["create", "update"],
        pipeline_id: str | None,
        base_pipeline_id: str | None,
        config: dict[str, Any] | None,
        language: str | None,
        make_preferred: bool,
    ) -> dict[str, Any]:
        """Send a stored pipeline with ``config`` merged over it.

        Core's create and update both take the whole pipeline, so the stored
        one (the one updated, or the one a create clones) supplies every field
        ``config`` leaves out. Core validates the result."""
        if language is not None:
            # A caller passing language here means the pipeline's language, which lives
            # in config; ignoring it would report a change that was not made.
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    f"action='{action}' takes the pipeline's language in config",
                    context={"action": action},
                    suggestions=[f"Pass config={{'language': '{language}'}} instead."],
                )
            )
        if action == "update" and pipeline_id is None:
            _missing("update", "pipeline_id")
        config = {k: v for k, v in (config or {}).items() if k != "id"}
        if not config and not make_preferred:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "No Assist pipeline changes requested",
                    context={"action": action, "pipeline_id": pipeline_id},
                    suggestions=[
                        "Pass the fields to change in config.",
                        "Use action='set_preferred' to only change the preferred pipeline.",
                    ],
                )
            )

        payload = command_payload(f"assist_pipeline/pipeline/{action}", config)
        source = await self._get_pipeline(
            pipeline_id if action == "update" else base_pipeline_id
        )
        message = {**source, **payload}
        # The stored pipeline's own id would replace the WebSocket message id.
        message.pop("id", None)
        if action == "update":
            message["pipeline_id"] = pipeline_id

        try:
            written = await self._send(
                message,
                operation=f"{action} Assist pipeline",
                pipeline_id=pipeline_id,
            )
        except HomeAssistantConnectionError as exc:
            # A repeated update writes the same settings; a repeated
            # create makes a second pipeline.
            if action == "update":
                raise
            _unanswered(
                exc,
                "create",
                "Home Assistant may have created it: look for its name with "
                "action='list' before creating it again.",
                {"name": message.get("name")},
            )
        operation = "created" if action == "create" else "updated"
        result = {
            "success": True,
            "operation": operation,
            "pipeline_id": written["id"],
            "pipeline": written,
            "preferred_changed": make_preferred,
            "message": f"Assist pipeline {operation}: {written['name']}",
        }
        if make_preferred:
            try:
                await self._set_preferred(written["id"])
            except (ToolError, HomeAssistantConnectionError) as exc:
                # Written either way; failing the call would hide a new pipeline's ID.
                # Refused or never sent: not made (false); a lost answer: null.
                known = isinstance(exc, ToolError) or exc.never_sent
                result["preferred_changed"] = False if known else None
                result["warnings"] = [
                    "Home Assistant did not confirm making it preferred: retry "
                    f"with action='set_preferred', pipeline_id='{written['id']}'."
                ]
        return result

    async def _delete(self, pipeline_id: str | None) -> dict[str, Any]:
        """Delete a pipeline; the result keeps its settings for a re-create."""
        if pipeline_id is None:
            _missing("delete", "pipeline_id")
        pipeline = await self._get_pipeline(pipeline_id)
        try:
            await self._send(
                {
                    "type": "assist_pipeline/pipeline/delete",
                    "pipeline_id": pipeline_id,
                },
                operation="delete Assist pipeline",
                pipeline_id=pipeline_id,
                hints={
                    "not_allowed": "Home Assistant refuses to delete the "
                    "preferred pipeline: make another one preferred with "
                    "action='set_preferred' first."
                },
            )
        except HomeAssistantConnectionError as exc:
            _unanswered(
                exc,
                "delete",
                "Home Assistant may have deleted it: check with action='list', "
                "and re-create it from deleted_pipeline with action='create' "
                "if it is gone.",
                {"pipeline_id": pipeline_id, "deleted_pipeline": pipeline},
            )
        return {
            "success": True,
            "operation": "delete",
            "pipeline_id": pipeline_id,
            "deleted_pipeline": pipeline,
            "message": f"Deleted Assist pipeline: {pipeline['name']}",
        }

    async def _options(
        self, language: str | None, engine_id: str | None
    ) -> dict[str, Any]:
        """Core's own lists of what a pipeline's fields accept."""
        filters = {"language": language} if language else {}
        lists: dict[str, dict[str, Any]] = {
            "languages": {"type": "assist_pipeline/language/list"},
            "conversation_agents": {"type": "conversation/agent/list", **filters},
            "stt_engines": {"type": "stt/engine/list", **filters},
            "tts_engines": {"type": "tts/engine/list", **filters},
        }
        if engine_id is not None:
            if engine_id.startswith("wake_word."):
                lists["wake_words"] = {"type": "wake_word/info", "entity_id": engine_id}
            elif language:
                lists["tts_voices"] = {
                    "type": "tts/engine/voices",
                    "engine_id": engine_id,
                    "language": language,
                }
            else:
                _missing(
                    "options",
                    "language to list a text-to-speech engine's voices",
                    "Pass language, e.g. language='en'.",
                )
        answers = await asyncio.gather(
            *(
                self._send(message, operation=f"read {key}")
                for key, message in lists.items()
            )
        )
        return {
            "success": True,
            "operation": "options",
            **dict(zip(lists, answers, strict=True)),
        }

    async def _runs(
        self, pipeline_id: str | None, run_id: str | None
    ) -> dict[str, Any]:
        """The debug record Core keeps of a pipeline's recent runs."""
        if pipeline_id is None:
            _missing("runs", "pipeline_id")
        if run_id is None:
            message = {
                "type": "assist_pipeline/pipeline_debug/list",
                "pipeline_id": pipeline_id,
            }
        else:
            message = {
                "type": "assist_pipeline/pipeline_debug/get",
                "pipeline_id": pipeline_id,
                "pipeline_run_id": run_id,
            }
        data = await self._send(
            message,
            operation="read Assist pipeline runs",
            pipeline_id=pipeline_id,
            hints={
                "not_found": "Home Assistant keeps the last 10 runs per "
                "pipeline until a restart: omit run_id to list them."
            },
        )
        # Core lists an unknown pipeline as one without runs, and keeps the runs
        # of a deleted one: only an empty list needs the pipeline looked up.
        if run_id is None and not data.get("pipeline_runs"):
            await self._get_pipeline(pipeline_id)
        return {
            "success": True,
            "operation": "runs",
            "pipeline_id": pipeline_id,
            "run_id": run_id,
            **data,
        }

    async def _run_intent(
        self,
        sentence: str,
        pipeline_id: str | None,
        conversation_id: str | None,
    ) -> tuple[str | None, str | None, dict[str, Any]]:
        """Run a pipeline's intent stage as for typed text (no satellite or area)."""
        params: dict[str, Any] = {
            "start_stage": "intent",
            "end_stage": "intent",
            "input": {"text": sentence},
        }
        if pipeline_id is not None:
            params["pipeline"] = pipeline_id
        if conversation_id is not None:
            params["conversation_id"] = conversation_id
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        try:
            subscription, queue = await ws.subscribe_command(
                "assist_pipeline/run", **params
            )
        except HomeAssistantCommandError as exc:
            _refuse_run(
                {"error": str(exc), **exc.refusal_fields()},
                pipeline_id,
                conversation_id,
                started=False,
            )
        except TimeoutError:
            # Core acknowledges only after validating and starts the run at once; a
            # release cancels it as soon as Core holds it (at the timeout, or on the
            # late acknowledgement), possibly after the agent acted.
            _connection_lost(
                "Home Assistant did not acknowledge the Assist pipeline run in time",
                pipeline_id=pipeline_id,
                timeout=True,
            )
        except (HomeAssistantConnectionError, OSError, WebSocketException) as exc:
            # Only a run provably never sent passes through: a failing send may
            # have delivered the command, and a close after it loses the answer.
            if isinstance(exc, HomeAssistantConnectionError) and exc.never_sent:
                raise
            _connection_lost(str(exc), pipeline_id=pipeline_id)
        try:
            return await self._read_run(queue, pipeline_id, conversation_id)
        finally:
            await ws.release_subscription(subscription)

    @staticmethod
    async def _read_run(
        queue: asyncio.Queue[dict[str, Any]],
        pipeline_id: str | None,
        conversation_id: str | None,
    ) -> tuple[str | None, str | None, dict[str, Any]]:
        """Read a run's events: the pipeline that ran, the agent its intent
        stage was set to ask, and Core's intent-end data."""
        ran, engine = pipeline_id, None
        ended_without_answer = False
        deadline = asyncio.get_running_loop().time() + RUN_DEADLINE_S
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    message = await queue.get()
            except asyncio.QueueShutDown:
                _connection_lost(
                    "The connection closed before the Assist pipeline run answered",
                    pipeline_id=ran,
                )
            except TimeoutError:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.SERVICE_CALL_FAILED,
                        "The Assist pipeline run ended without an answer"
                        if ended_without_answer
                        else "The Assist pipeline run gave no answer in time and"
                        " may still be running",
                        context={"pipeline_id": ran, "operation": "process"},
                        suggestions=[_MAY_HAVE_ACTED, _read_the_run(ran)],
                    )
                )
            event = message.get("event") or {}
            data = event.get("data") or {}
            kind = event.get("type")
            if kind == "run-start":
                ran = data.get("pipeline", ran)
            elif kind == "intent-start":
                engine = data.get("engine")
            elif kind == "intent-end":
                # Core sets the continuing agent right after intent-end, with no
                # await between, so the release that cancels the run loses nothing.
                return ran, engine, data
            elif kind == "error":
                _refuse_run(
                    {"error": data.get("message"), "error_code": data.get("code")},
                    ran,
                    conversation_id,
                    started=True,
                )
            elif kind == "run-end":
                ended_without_answer = True
                deadline = asyncio.get_running_loop().time() + RUN_GRACE_S

    @staticmethod
    def _speech_text(response: dict[str, Any]) -> str | None:
        """Extract the plain-text reply from an HA conversation response."""
        speech = response.get("speech")
        if not isinstance(speech, dict):
            return None
        plain = speech.get("plain")
        if not isinstance(plain, dict):
            return None
        text = plain.get("speech")
        return text if isinstance(text, str) else None

    async def _ask_agent(self, payload: dict[str, Any], agent_id: str | None) -> Any:
        """Send a sentence straight to one agent through Core's REST API."""
        try:
            return await self._client._request(
                "POST", "/conversation/process", json=payload
            )
        except HomeAssistantConnectionError as exc:
            # Core cancels the request when the client gives up, possibly
            # after a slow agent (an LLM making tool calls) acted.
            if not exc.never_sent:
                _connection_lost(
                    f"Home Assistant did not answer the sentence ({exc})",
                    agent_id=agent_id,
                    timeout=exc.timed_out,
                )
            raise
        except HomeAssistantAPIError as exc:
            status = exc.status_code
            # Core answers 500 when the agent raises anything but a
            # HomeAssistantError (even after a tool call); so can a proxy.
            if status == 500:
                raise_tool_error(
                    create_error_response(
                        ErrorCode.SERVICE_CALL_FAILED,
                        f"The conversation agent or a proxy failed: {exc}",
                        context={"agent_id": agent_id, "operation": "process"},
                        suggestions=[_MAY_HAVE_ACTED],
                    )
                )
            # A gateway answers these even after it handed the sentence to
            # Core, a 503 with a body too (Envoy, Fastly); Core's own empty 503
            # and Cloudflare's 521-523, 525 and 526 come before any agent, and
            # every other status passes through as a refusal.
            empty = exc.response_data == {"message": ""}
            if status in (502, 504, 520, 524) or (status == 503 and not empty):
                _connection_lost(
                    f"Home Assistant did not answer the sentence ({exc})",
                    agent_id=agent_id,
                    timeout=status in (504, 524),
                )
            raise

    async def _process_sentence(
        self,
        *,
        sentence: str | None,
        language: str | None,
        conversation_id: str | None,
        agent_id: str | None,
        pipeline_id: str | None,
    ) -> dict[str, Any]:
        """Run a sentence through a pipeline, or straight to one agent."""
        if sentence is None or not sentence.strip():
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_MISSING_PARAMETER,
                    "action='process' requires a non-empty sentence",
                    context={"action": "process"},
                    suggestions=[
                        "Pass the command to run, e.g. "
                        "sentence='turn on the kitchen light'."
                    ],
                )
            )
        direct = agent_id is not None or language is not None
        if direct and pipeline_id is not None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    "pipeline_id runs the pipeline as it is configured; agent_id "
                    "and language send the sentence to one agent without a "
                    "pipeline",
                    context={"action": "process"},
                    suggestions=[
                        "Omit agent_id and language to run the pipeline.",
                        "Omit pipeline_id to ask one agent directly.",
                    ],
                )
            )

        if direct:
            payload: dict[str, Any] = {"text": sentence} | {
                field: value
                for field, value in (
                    ("language", language),
                    ("conversation_id", conversation_id),
                    ("agent_id", agent_id),
                )
                if value is not None
            }
            result = await self._ask_agent(payload, agent_id)
            processed_locally = None
        else:
            pipeline_id, agent_id, answer = await self._run_intent(
                sentence, pipeline_id, conversation_id
            )
            result = answer.get("intent_output")
            processed_locally = answer.get("processed_locally")

        response = result.get("response") if isinstance(result, dict) else None
        if not (
            isinstance(response, dict)
            and isinstance(response.get("response_type"), str)
            and isinstance(response.get("data"), dict)
        ):
            # IntentResponse.as_dict always writes response_type and data, so a body
            # missing either is malformed, e.g. an empty or undecodable 2xx body
            # (the client normalizes it to {}) or an intent-end without intent_output.
            # The agent may have run before its answer was lost or mangled.
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    "Unexpected Assist conversation response",
                    context={
                        "action": "process",
                        "pipeline_id": pipeline_id,
                        "agent_id": agent_id,
                    },
                    suggestions=[
                        _MAY_HAVE_ACTED,
                        "Check that the conversation agent is loaded and responding",
                    ],
                )
            )
        response_type: str = response["response_type"]
        data: dict[str, Any] = response["data"]

        speech = self._speech_text(response)
        failed = data.get("failed", [])
        error_code = data.get("code") if response_type == "error" else None
        process_result: dict[str, Any] = {
            "success": True,
            "operation": "process",
            "pipeline_id": pipeline_id,
            "agent_id": agent_id,
            "processed_locally": processed_locally,
            "response_type": response_type,
            "speech": speech,
            "language": response.get("language") or language,
            "conversation_id": result.get("conversation_id"),
            "continue_conversation": result.get("continue_conversation", False),
            "service_calls": {
                "success": data.get("success", []),
                "failed": failed,
            },
            "error_code": error_code,
            "message": speech or f"Assist responded with {response_type}",
        }

        # HA raises only when no target succeeded, so a partial failure keeps
        # response_type 'action_done' and the intent's ordinary speech. Without
        # a warning the caller reads "Turned on the lights" and never looks in
        # service_calls.failed.
        warnings: list[str] = []
        if failed:
            failed_targets = ", ".join(
                str(target.get("id") or target.get("name") or "unknown target")
                for target in failed
                if isinstance(target, dict)
            )
            warnings.append(
                f"{len(failed)} target(s) the intent resolved failed"
                + (f": {failed_targets}" if failed_targets else "")
                + ". See service_calls.failed."
            )
        # Core matched the intent but its handler raised: it refused (e.g. an
        # entity lacking the feature), every service call raised, or it failed
        # after acting on some targets.
        if error_code == "failed_to_handle":
            warnings.append(
                f"Assist matched the intent but handling it failed. {_MAY_HAVE_ACTED}"
            )
        elif error_code == "unknown":
            # Core answers this way when an agent raises a HomeAssistantError (even
            # after a tool call) or a local intent handler raises unexpectedly.
            warnings.append(
                "Home Assistant reported an unknown error; speech carries its "
                f"message. {_MAY_HAVE_ACTED}"
            )
        if warnings:
            process_result["warnings"] = warnings
        return process_result

    @tool(
        name="ha_manage_pipeline",
        tags={"Assist"},
        # action='process' answers with whatever the conversation agent
        # says, and that agent can be a cloud LLM, so the tool carries
        # externally-authored content back to the client.
        annotations=write_hints(
            "Manage Assist Pipeline",
            destructive=True,
            idempotent=False,
            open_world=True,
        ),
    )
    @log_tool_usage
    async def ha_manage_pipeline(
        self,
        action: Annotated[
            PipelineAction,
            Field(
                description=(
                    "Pipeline operation: list, get, create, update, delete, "
                    "set_preferred, options, runs, or process."
                ),
            ),
        ],
        pipeline_id: Annotated[
            str | None,
            Field(
                description=(
                    "Assist pipeline ID. Required for update, delete, "
                    "set_preferred and runs. For get and process, omit it for "
                    "the preferred pipeline."
                ),
                default=None,
            ),
        ] = None,
        config: Annotated[
            dict[str, Any] | None,
            JSON_STRING_COERCION,
            Field(
                description=(
                    "For create and update, the pipeline fields to set, keyed "
                    "as action='get' returns them (e.g. conversation_engine, "
                    "tts_voice; null clears a field Home Assistant allows to "
                    "be empty). Fields you omit keep the stored pipeline's "
                    "value: the updated one, or the one a create clones."
                ),
                default=None,
            ),
        ] = None,
        base_pipeline_id: Annotated[
            str | None,
            Field(
                description=(
                    "Pipeline ID to clone when creating. Omit to clone the "
                    "preferred pipeline."
                ),
                default=None,
            ),
        ] = None,
        make_preferred: Annotated[
            bool,
            Field(
                description=(
                    "For create and update, also set the resulting pipeline as "
                    "preferred; preferred_changed is false if the pipeline was not "
                    "made preferred, null if Home Assistant's answer was lost."
                ),
                default=False,
            ),
        ] = False,
        sentence: Annotated[
            str | None,
            Field(
                description=(
                    "Natural-language command to run through Assist. Required "
                    "for process."
                ),
                default=None,
            ),
        ] = None,
        conversation_id: Annotated[
            str | None,
            Field(
                description=(
                    "For process, the conversation to continue. Returned in the "
                    "response so follow-up sentences keep their context; repeat "
                    "the turn's pipeline_id, or its agent_id and language, so the "
                    "follow-up reaches the same agent."
                ),
                default=None,
            ),
        ] = None,
        agent_id: Annotated[
            str | None,
            Field(
                description=(
                    "For process, the conversation agent to ask, e.g. "
                    "'conversation.home_assistant'; not with pipeline_id."
                ),
                default=None,
            ),
        ] = None,
        language: Annotated[
            str | None,
            Field(
                description=(
                    "For process, the language to recognise the sentence in; "
                    "not with pipeline_id. For options, narrows each listed agent's "
                    "and engine's supported_languages to this language: an "
                    "empty list means it does not support it, an agent's '*' every "
                    "language. A pipeline's own language is set in config."
                ),
                default=None,
            ),
        ] = None,
        engine_id: Annotated[
            str | None,
            Field(
                description=(
                    "For options, a text-to-speech engine to list the voices "
                    "of (needs language), or a wake_word entity to list its "
                    "wake words."
                ),
                default=None,
            ),
        ] = None,
        run_id: Annotated[
            str | None,
            Field(
                description=(
                    "For runs, the pipeline_run_id whose events to read. Omit "
                    "to list the runs Home Assistant holds: the last 10 per "
                    "pipeline, in memory until a restart."
                ),
                default=None,
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Manage Home Assistant Assist pipelines.

        Use action='list' to discover pipeline IDs and the preferred one,
        action='get' to read one pipeline, action='create', 'update' or
        'delete' to change pipelines, and action='set_preferred' to choose
        the preferred one. action='options' lists what a pipeline's fields
        accept: languages, conversation agents, and speech-to-text and
        text-to-speech engines. action='runs' reads the debug record Home
        Assistant keeps of a pipeline's recent runs, the one its Assist debug
        view shows. create, update, delete, set_preferred and runs need an
        administrator's token.

        action='process' runs a sentence through a pipeline's intent stage as
        typed text, without a satellite's device or area. A matched intent
        executes: it turns on the light rather than reporting that it would.
        Automations' conversation triggers are checked before an agent answers,
        running a matching automation: the built-in agent checks them itself;
        for another agent the pipeline checks them first and, with
        prefer_local_intents, Home Assistant's local intents, unless that agent
        asked to continue the conversation. With agent_id or language the
        sentence goes to that one agent (the built-in one unless agent_id names
        another) without a pipeline, so an agent other than the built-in one
        gets it unchecked. Use ha_call_service to act on an entity directly;
        use this to test what Assist itself understands. The result carries
        response_type ('action_done', 'query_answer' or 'error') and, on an
        error, error_code such as 'no_intent_match': Assist declining a
        sentence is an answer, not a tool failure. agent_id is the pipeline's
        agent (the one continuing the conversation, if any), named even when
        Home Assistant answered in its place. processed_locally is true when
        Home Assistant answered by itself: always for the built-in agent, and
        for another agent when an automation trigger or a local intent answered
        instead of it. With agent_id or language, processed_locally is null and
        agent_id is the one passed (null with language alone).

        Home Assistant cannot restore a deleted pipeline; the delete result
        returns its settings as read just before the delete, for an
        action='create', which gives the new pipeline a new ID. Satellites set
        to a deleted or renamed pipeline fall back to the preferred one, and
        re-creating it does not set them back: set their pipeline select again.

        EXAMPLES:
        - Read the preferred pipeline: ha_manage_pipeline(action="get")
        - Clone the preferred pipeline with another agent: ha_manage_pipeline(action="create", config={"name": "Local Assist", "conversation_engine": "conversation.local_llm"})
        - Clear a pipeline's TTS voice: ha_manage_pipeline(action="update", pipeline_id="<id>", config={"tts_voice": null})
        - Voices of an engine: ha_manage_pipeline(action="options", engine_id="tts.piper", language="en")
        - Run a sentence through a pipeline: ha_manage_pipeline(action="process", sentence="turn on the kitchen light", pipeline_id="<id>")
        - Continue a conversation: ha_manage_pipeline(action="process", sentence="and the hallway?", conversation_id="<id from the previous response>", pipeline_id="<same id>")
        """
        try:
            if action == "list":
                return await self._list()
            if action == "get":
                return await self._get(pipeline_id)
            if action == "set_preferred":
                return await self._set_preferred(pipeline_id)
            if action == "delete":
                return await self._delete(pipeline_id)
            if action == "options":
                return await self._options(language, engine_id)
            if action == "runs":
                return await self._runs(pipeline_id, run_id)
            if action == "process":
                return await self._process_sentence(
                    sentence=sentence,
                    language=language,
                    conversation_id=conversation_id,
                    agent_id=agent_id,
                    pipeline_id=pipeline_id,
                )
            return await self._write(
                action=action,
                pipeline_id=pipeline_id,
                base_pipeline_id=base_pipeline_id,
                config=config,
                language=language,
                make_preferred=make_preferred,
            )

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            exception_to_structured_error(
                e,
                context={"action": action, "pipeline_id": pipeline_id},
                suggestions=[
                    "Check Home Assistant connection",
                    "Use ha_manage_pipeline(action='list') to inspect existing pipeline values",
                    "Use ha_manage_pipeline(action='options') to find conversation agent IDs",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises


def register_assist_pipeline_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Assist pipeline tools."""
    register_tool_methods(mcp, AssistPipelineTools(client))
