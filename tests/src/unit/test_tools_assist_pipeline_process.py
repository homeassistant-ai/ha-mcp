"""ha_manage_pipeline runs sentences through Core's Assist pipelines.

The tool runs on the server's own client connected to a real ``hass`` with
Core's ``assist_pipeline`` and ``conversation`` integrations: every run event
the tool reads is Core's own. A sentence reaches Core's built-in agent or a
conversation agent registered the way an integration does, so each answer is
Core's serialization of a real ``ConversationResult``. Only the proxy tests put
a gateway in front of Core, and it answers in Core's place.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any, cast
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from homeassistant.components import conversation
from homeassistant.components.assist_pipeline import websocket_api as pipeline_ws
from homeassistant.components.conversation.chat_log import current_chat_log
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.websockets.exceptions import ConnectionClosedError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
)
from ha_mcp.tools import tools_assist_pipeline
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools

from ._assist_pipeline_core import (
    HALLWAY,
    KITCHEN,
    RecordingAgent,
    core_result,
    crashed,
    stored_pipeline,
)
from ._assist_pipeline_core import agent as agent
from ._assist_pipeline_core import agent_pipeline as agent_pipeline
from ._assist_pipeline_core import preferred as preferred
from ._assist_pipeline_core import tool as tool
from ._backup_snapshot_core import spy_on_release
from ._command_faults import dropped_on, pooled_socket
from ._gateway import Gateway
from ._gateway import gateway as gateway
from ._gateway import gateway_client as gateway_client
from ._tool_errors import rejected_call_body
from ._ws_transport import abort_transport, until

# --- what is refused before Home Assistant is asked ---------------------------


@pytest.mark.parametrize(
    "direct", [{"agent_id": "conversation.home_assistant"}, {"language": "en"}]
)
async def test_process_refuses_a_pipeline_with_an_agent_or_a_language(
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    direct: dict[str, str],
) -> None:
    """A pipeline run takes its agent and language from the pipeline, so
    either one beside pipeline_id would be dropped or would bypass the
    pipeline that the result names."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process",
            sentence="turn on the light",
            pipeline_id=agent_pipeline,
            **direct,
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert agent.inputs == []


@pytest.mark.parametrize("sentence", [None, "   "])
async def test_process_without_a_usable_sentence_sends_nothing(
    tool: AssistPipelineTools, agent: RecordingAgent, sentence: str | None
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence=sentence, agent_id=agent.agent_id
        )
    )

    assert body["error"]["code"] == "VALIDATION_MISSING_PARAMETER"
    assert agent.inputs == []


# --- Home Assistant not answering ---------------------------------------------


@pytest.mark.parametrize("agent_id", [None, "conversation.home_assistant"])
async def test_process_with_core_unreachable_sent_nothing(
    hass: HomeAssistant, unreachable_client: HomeAssistantClient, agent_id: str | None
) -> None:
    """A connection that never opened sent no sentence: the error neither says
    the agent may have acted nor carries the sentence."""
    body = await rejected_call_body(
        AssistPipelineTools(unreachable_client).ha_manage_pipeline(
            action="process",
            sentence="unlock the front door for Alex",
            agent_id=agent_id,
        )
    )

    assert body["success"] is False
    assert "Alex" not in str(body)
    assert "may have acted" not in str(body)


async def process_through(client: HomeAssistantClient) -> dict[str, Any]:
    """The error body of a sentence sent through ``client``."""
    return await rejected_call_body(
        AssistPipelineTools(client).ha_manage_pipeline(
            action="process",
            sentence="unlock the door",
            agent_id="conversation.home_assistant",
        )
    )


# --- process --------------------------------------------------------------------


async def test_process_runs_the_pipeline_and_flattens_the_answer(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    result = await tool.ha_manage_pipeline(
        action="process",
        sentence="turn on the kitchen light",
        pipeline_id=agent_pipeline,
    )

    (seen,) = agent.inputs
    assert seen.text == "turn on the kitchen light"
    kitchen = {"name": "Kitchen light", "type": "entity", "id": "light.kitchen"}
    assert result == {
        "success": True,
        "operation": "process",
        "pipeline_id": agent_pipeline,
        "agent_id": agent.agent_id,
        "processed_locally": False,
        "response_type": "action_done",
        "speech": "Turned on the light",
        "language": seen.language,
        "conversation_id": seen.conversation_id,
        "continue_conversation": True,
        "service_calls": {"success": [kitchen], "failed": []},
        "error_code": None,
        "message": "Turned on the light",
    }


async def test_process_continues_the_conversation_core_returned(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    first = await tool.ha_manage_pipeline(
        action="process",
        sentence="turn on the kitchen light",
        pipeline_id=agent_pipeline,
    )
    await tool.ha_manage_pipeline(
        action="process",
        sentence="and the hallway?",
        pipeline_id=agent_pipeline,
        conversation_id=first["conversation_id"],
    )

    assert [seen.conversation_id for seen in agent.inputs] == [
        first["conversation_id"]
    ] * 2


async def test_process_names_the_agent_continuing_the_conversation(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """agent_id is the agent continuing the conversation, not the one the
    pipeline names now."""
    first = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    stored = await stored_pipeline(core_client, agent_pipeline)
    await core_result(
        core_client,
        **{key: value for key, value in stored.items() if key != "id"}
        | {"conversation_engine": "conversation.home_assistant"},
        type="assist_pipeline/pipeline/update",
        pipeline_id=agent_pipeline,
    )

    second = await tool.ha_manage_pipeline(
        action="process",
        sentence="and the hallway?",
        pipeline_id=agent_pipeline,
        conversation_id=first["conversation_id"],
    )

    assert second["agent_id"] == agent.agent_id
    assert len(agent.inputs) == 2


async def test_process_answers_an_automations_conversation_trigger_before_the_agent(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """A pipeline whose agent is not the built-in one checks automations'
    conversation triggers first, which that agent alone does not; the result
    names the pipeline's agent and reports processed_locally true."""
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": {
                "triggers": [
                    {"trigger": "conversation", "command": "open the pod bay doors"}
                ],
                "actions": [{"set_conversation_response": "Opening them"}],
            }
        },
    )

    result = await tool.ha_manage_pipeline(
        action="process", sentence="open the pod bay doors", pipeline_id=agent_pipeline
    )

    assert agent.inputs == []
    assert result["speech"] == "Opening them"
    assert (result["agent_id"], result["processed_locally"]) == (agent.agent_id, True)


async def test_process_without_a_pipeline_runs_the_preferred_one(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """The run names the preferred pipeline, and its agent declining the
    sentence is an answer: neither a tool failure nor a warning."""
    result = await tool.ha_manage_pipeline(
        action="process", sentence="make me a sandwich"
    )

    assert result["pipeline_id"] == preferred
    assert result["response_type"] == "error"
    assert result["error_code"] == "no_intent_match"
    assert result["service_calls"] == {"success": [], "failed": []}
    assert "warnings" not in result


async def test_process_passes_core_not_finding_the_pipeline_through(
    tool: AssistPipelineTools, agent: RecordingAgent, preferred: str
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id="voice"
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert body["ha_error_code"] == "pipeline-not-found"
    assert "action='list'" in body["error"]["suggestion"]
    assert agent.inputs == []


async def test_process_points_a_pipeline_without_its_agent_to_its_settings(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core stores an agent it does not have and refuses the run."""
    stored = await stored_pipeline(core_client, agent_pipeline)
    await core_result(
        core_client,
        **{key: value for key, value in stored.items() if key != "id"}
        | {"conversation_engine": "conversation.gone"},
        type="assist_pipeline/pipeline/update",
        pipeline_id=agent_pipeline,
    )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["ha_error_code"] == "intent-not-supported"
    assert "conversation_engine" in body["error"]["suggestion"]


async def test_process_reports_core_timing_the_run_out(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core ends a run its timeout stopped and only then says why."""
    monkeypatch.setattr(pipeline_ws, "DEFAULT_PIPELINE_TIMEOUT", 1)
    agent.held = asyncio.Event()

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["ha_error_code"] == "timeout"
    hints = " ".join(body["error"]["suggestions"])
    assert "may have acted" in hints
    assert "action='runs'" in hints


async def test_process_reports_a_run_that_ended_without_an_answer(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """An agent cancelled from within, as when a task it awaits (its
    request to an LLM) is cancelled, ends the run with no error Core reports,
    possibly after the agent acted."""

    def cancelled(response: intent.IntentResponse) -> None:
        raise asyncio.CancelledError

    agent.reply = cancelled
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 0.1)

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert len(agent.inputs) == 1
    assert "ended without an answer" in body["error"]["message"]
    assert "may have acted" in body["error"]["suggestion"]
    assert "action='runs'" in " ".join(body["error"]["suggestions"])


async def test_process_stops_waiting_for_a_run_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """A run that gives no answer by the deadline, as with an agent that
    ignores Core's cancellation, is reported as possibly still running."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_DEADLINE_S", 0.5)
    agent.held = asyncio.Event()

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert len(agent.inputs) == 1
    assert "may still be running" in body["error"]["message"]
    assert "may have acted" in body["error"]["suggestion"]


async def test_process_stops_waiting_for_a_streaming_run_past_its_deadline(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The deadline covers the whole run: an agent that keeps streaming into the
    chat log, as an LLM agent does, makes Core send an event per delta and still
    does not keep the tool waiting."""

    async def deltas() -> AsyncIterator[Any]:
        yield {"role": "assistant"}
        while True:
            await asyncio.sleep(0.05)
            yield {"content": "."}

    async def streaming(user_input: conversation.ConversationInput) -> Any:
        agent.inputs.append(user_input)
        chat_log = current_chat_log.get()
        assert chat_log is not None
        async for _ in chat_log.async_add_delta_content_stream(
            agent.agent_id, deltas()
        ):
            pass

    monkeypatch.setattr(agent, "async_process", streaming)
    monkeypatch.setattr(tools_assist_pipeline, "RUN_DEADLINE_S", 0.5)

    # A deadline the stream keeps pushing out would wait for Core's own timeout.
    async with asyncio.timeout(10):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(
                action="process",
                sentence="turn on the light",
                pipeline_id=agent_pipeline,
            )
        )

    assert len(agent.inputs) == 1
    assert "may still be running" in body["error"]["message"]


def test_the_run_deadline_outlasts_core_run_timeout() -> None:
    """A deadline inside Core's own run timeout would cut off a slow agent
    that Core still lets answer."""
    assert tools_assist_pipeline.RUN_DEADLINE_S > pipeline_ws.DEFAULT_PIPELINE_TIMEOUT


async def test_process_waits_for_an_agent_slower_than_the_grace(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The grace only starts once the run ended; a slow agent is waited for."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 0.1)
    agent.held = asyncio.Event()
    running = asyncio.ensure_future(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )
    try:
        await until(lambda: bool(agent.inputs))
        await asyncio.sleep(0.3)
    finally:
        agent.held.set()
        result = await running

    assert result["speech"] == "Turned on the light"


async def test_the_sentence_stays_out_of_the_debug_log(
    tool: AssistPipelineTools,
    agent_pipeline: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run command, Core's intent-start event and the stored run that
    runs reads back all carry the sentence, and bug reports attach the debug
    log."""
    caplog.set_level(logging.DEBUG, logger="ha_mcp")
    await tool.ha_manage_pipeline(
        action="process", sentence="unlock the side door", pipeline_id=agent_pipeline
    )
    listed = await tool.ha_manage_pipeline(action="runs", pipeline_id=agent_pipeline)
    (run,) = listed["pipeline_runs"]
    await tool.ha_manage_pipeline(
        action="runs", pipeline_id=agent_pipeline, run_id=run["pipeline_run_id"]
    )

    logged = [r.getMessage() for r in caplog.records if r.name.startswith("ha_mcp")]
    assert any("assist_pipeline/run" in line for line in logged)
    assert any("pipeline_debug/get" in line for line in logged)
    assert any("intent-start" in line for line in logged)
    assert not [line for line in logged if "side door" in line]


@pytest.mark.parametrize("ends", ["answered", "failed"])
async def test_process_releases_the_run_subscription(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    ends: str,
) -> None:
    """Core keeps a subscription for the life of the pooled socket."""
    socket = await pooled_socket(core_client)
    release = spy_on_release(monkeypatch, socket)
    monkeypatch.setattr(
        socket, "send_json_message", AsyncMock(wraps=socket.send_json_message)
    )
    sent = cast(AsyncMock, socket.send_json_message)
    call = tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    if ends == "failed":
        agent.reply = crashed
        await rejected_call_body(call)
    else:
        _ = await call

    # A subscription's ID is the ID of the command that opened it.
    (run,) = [
        awaited.args[0]["id"]
        for awaited in sent.await_args_list
        if awaited.args[0]["type"] == "assist_pipeline/run"
    ]
    release.assert_awaited_once_with(run)


@pytest.mark.parametrize("closes", ["before-the-answer", "mid-run"])
async def test_process_reports_the_connection_closing_after_the_run_was_sent(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    closes: str,
) -> None:
    """Whether Core answered the run command yet or not, the client cannot
    tell how far the run got."""
    socket = await pooled_socket(core_client)
    call = tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    if closes == "before-the-answer":
        with dropped_on(hass, "assist_pipeline/run", socket):
            body = await rejected_call_body(call)
    else:
        agent.held = asyncio.Event()
        running = asyncio.ensure_future(rejected_call_body(call))
        try:
            await until(lambda: bool(agent.inputs))
            # Core answers a ping after the run's answer and events so far.
            await socket.send_command("ping")
            abort_transport(socket)
        finally:
            agent.held.set()
            body = await running

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "may have acted" in body["error"]["suggestion"]


async def test_process_points_a_conversation_core_cannot_continue_to_a_new_one(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The agent that asked to continue the conversation is gone."""
    first = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    entry = hass.config_entries.async_get_entry(agent.agent_id)
    assert entry is not None
    conversation.async_unset_agent(hass, entry)

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process",
            sentence="and the hallway?",
            pipeline_id=agent_pipeline,
            conversation_id=first["conversation_id"],
        )
    )

    assert body["ha_error_code"] == "intent-agent-not-found"
    assert body["conversation_id"] == first["conversation_id"]
    assert "Omit conversation_id" in body["error"]["suggestion"]


async def test_process_points_a_busy_conversation_to_waiting(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """A second sentence arrives while the agent still answers the first."""
    first = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    turn = {
        "action": "process",
        "pipeline_id": agent_pipeline,
        "conversation_id": first["conversation_id"],
    }
    agent.held = asyncio.Event()
    answering = asyncio.ensure_future(
        tool.ha_manage_pipeline(sentence="and the hallway?", **turn)
    )
    try:
        await until(lambda: len(agent.inputs) == 2)
        # Admitted by mistake, the turn would wait on the held agent.
        async with asyncio.timeout(10):
            body = await rejected_call_body(
                tool.ha_manage_pipeline(sentence="and the kitchen?", **turn)
            )
    finally:
        agent.held.set()
        _ = await answering

    assert body["ha_error_code"] == "intent-busy"
    assert "once that finishes" in " ".join(body["error"]["suggestions"])


async def test_process_reports_the_error_core_ended_the_run_with(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Without a pipeline_id the error still names the pipeline that ran."""
    await core_result(
        core_client,
        type="assist_pipeline/pipeline/set_preferred",
        pipeline_id=agent_pipeline,
    )
    agent.reply = crashed

    body = await rejected_call_body(
        tool.ha_manage_pipeline(action="process", sentence="turn on the light")
    )

    assert body["ha_error_code"] == "intent-failed"
    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    hints = " ".join(body["error"]["suggestions"])
    assert "may have acted" in hints
    assert f"pipeline_id='{agent_pipeline}'" in hints
    assert body["pipeline_id"] == agent_pipeline


async def test_process_points_an_agent_id_given_as_pipeline_id_to_the_list(
    tool: AssistPipelineTools, agent: RecordingAgent, preferred: str
) -> None:
    """Core reads any conversation.* id as a pipeline and refuses one naming
    no agent with an unknown error."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process",
            sentence="turn on the light",
            pipeline_id="conversation.typo",
        )
    )

    assert body["ha_error_code"] == "unknown_error"
    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert "action='list'" in body["error"]["suggestion"]


@pytest.mark.parametrize("failure", ["closed", "os"])
async def test_process_with_the_send_failing_may_have_acted(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
    failure: str,
) -> None:
    """A send that raises cannot tell whether the run command left first."""
    socket = await pooled_socket(core_client)
    if failure == "closed":
        monkeypatch.setattr(
            socket,
            "send_json_message",
            AsyncMock(side_effect=ConnectionClosedError(None, None)),
        )
    else:
        monkeypatch.setattr(
            socket, "send_json_message", AsyncMock(side_effect=OSError("broken pipe"))
        )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "may have acted" in body["error"]["suggestion"]


async def test_process_with_the_run_never_sent_has_not_acted(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
) -> None:
    socket = await pooled_socket(core_client)
    monkeypatch.setattr(
        socket,
        "subscribe_command",
        AsyncMock(side_effect=HomeAssistantCommandNotSent("not authenticated")),
    )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "may have acted" not in str(body)


async def test_process_classifies_an_acknowledgement_timeout_as_possibly_acted_on(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
) -> None:
    """A run whose acknowledgement did not come in time is reported as one
    that may have acted: Core acknowledges a run only after validating it and
    starts it at once. The run never reaches Core here; the client's late
    acknowledgement and release are the subject of its own tests."""
    socket = await pooled_socket(core_client)
    monkeypatch.setattr(
        socket, "subscribe_command", AsyncMock(side_effect=TimeoutError())
    )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", pipeline_id=agent_pipeline
        )
    )

    subscribe = socket.subscribe_command
    assert isinstance(subscribe, AsyncMock)
    (run,) = subscribe.await_args_list
    assert run.args == ("assist_pipeline/run",)
    assert run.kwargs["pipeline"] == agent_pipeline
    assert run.kwargs["input"] == {"text": "turn on the light"}
    assert body["error"]["code"] == "CONNECTION_TIMEOUT"
    assert "may have acted" in body["error"]["suggestion"]


async def test_process_with_an_agent_skips_the_pipeline(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    result = await tool.ha_manage_pipeline(
        action="process",
        sentence="and the hallway?",
        language="de",
        conversation_id="01JPREV",
        agent_id=agent.agent_id,
    )

    (seen,) = agent.inputs
    assert (seen.language, seen.conversation_id) == ("de", "01JPREV")
    assert (result["pipeline_id"], result["agent_id"]) == (None, agent.agent_id)
    assert result["processed_locally"] is None


async def test_process_with_only_a_language_asks_the_default_agent(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    """No pipeline runs: Core's assist_pipeline is not even set up here."""
    result = await tool.ha_manage_pipeline(
        action="process", sentence="make me a sandwich", language="en"
    )

    assert result["pipeline_id"] is None
    assert result["error_code"] == "no_intent_match"


async def test_process_warns_when_some_targets_failed(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Core raises only when no target succeeded, so one failing integration
    still comes back as action_done with the intent's ordinary speech."""

    def partly_failed(response: intent.IntentResponse) -> None:
        response.async_set_speech("Turned on the lights")
        response.async_set_results([KITCHEN], [HALLWAY])

    agent.reply = partly_failed

    result = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the lights", pipeline_id=agent_pipeline
    )

    assert result["message"] == "Turned on the lights"
    assert result["service_calls"]["failed"] == [
        {"name": "Hallway light", "type": "entity", "id": "light.hallway"}
    ]
    assert result["warnings"] == [
        "1 target(s) the intent resolved failed: light.hallway. "
        "See service_calls.failed."
    ]


async def test_process_warns_when_handling_the_intent_failed(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    def failed_to_handle(response: intent.IntentResponse) -> None:
        response.async_set_error(
            intent.IntentResponseErrorCode.FAILED_TO_HANDLE,
            "Sorry, something went wrong",
        )

    agent.reply = failed_to_handle

    result = await tool.ha_manage_pipeline(
        action="process",
        sentence="turn on the kitchen light",
        pipeline_id=agent_pipeline,
    )

    assert result["success"] is True
    assert result["error_code"] == "failed_to_handle"
    (warning,) = result["warnings"]
    assert "handling it failed" in warning
    assert "may have acted" in warning


async def test_process_warns_when_the_agent_failed(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Core answers an agent's HomeAssistantError as an error response."""

    def failed(response: intent.IntentResponse) -> None:
        raise HomeAssistantError("Rate limited")

    agent.reply = failed

    result = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )

    assert result["error_code"] == "unknown"
    assert "may have acted" in result["warnings"][0]


async def test_process_with_an_agent_that_crashed_may_have_acted(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    """Without a pipeline Core answers an agent's exception other than a
    HomeAssistantError with a 500."""
    agent.reply = crashed

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", agent_id=agent.agent_id
        )
    )

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert "may have acted" in body["error"]["suggestion"]
    assert body["agent_id"] == agent.agent_id


async def test_process_with_an_agent_id_naming_no_agent_has_not_acted(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    """Core refuses the id with a 400 before any agent runs."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="turn on the light", agent_id="conversation.typo"
        )
    )

    assert agent.inputs == []
    assert "may have acted" not in str(body)


async def test_process_with_core_stopping_has_not_acted(
    hass: HomeAssistant, tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    """Core answers 503 while it stops, before any agent runs."""
    hass.set_state(CoreState.stopping)
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="unlock the door", agent_id=agent.agent_id
        )
    )

    assert agent.inputs == []
    assert "may have acted" not in str(body)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (502, "CONNECTION_FAILED"),
        (503, "CONNECTION_FAILED"),
        (504, "CONNECTION_TIMEOUT"),
        (520, "CONNECTION_FAILED"),
        (524, "CONNECTION_TIMEOUT"),
    ],
)
async def test_process_through_a_proxy_that_lost_the_answer_may_have_acted(
    gateway: Gateway, gateway_client: HomeAssistantClient, status: int, code: str
) -> None:
    """A reverse proxy answers 502, 504, a 503 with a body, or Cloudflare's
    520 and 524 even after it handed the sentence to Core; here the gateway
    answers without forwarding."""
    gateway.outages.append(status)

    body = await process_through(gateway_client)

    assert gateway.requests == ["POST /api/conversation/process"]
    assert body["error"]["code"] == code
    assert "may have acted" in body["error"]["suggestion"]
    assert body["agent_id"] == "conversation.home_assistant"


@pytest.fixture(
    params=[
        (503, {"error": "no healthy upstream"}),
        (503, ["upstream down"]),
        (502, {"message": 502, "detail": "upstream down"}),
    ],
    ids=["503-without-message", "503-array", "502-number-message"],
)
def gateway_json(gateway: Gateway, request: pytest.FixtureRequest) -> int:
    """The gateway answers the sentence with JSON of its own, not Core's
    shape, and the fixture gives its status. Request it before
    ``gateway_client``, which builds the gateway's app, and so reads its
    routes, only once."""
    status, payload = request.param

    async def answer(_: web.Request) -> web.Response:
        return web.json_response(payload, status=status)

    gateway.routes.append(web.post("/api/conversation/process", answer))
    return status


async def test_process_through_a_proxy_answering_in_its_own_json_may_have_acted(
    gateway_json: int, gateway_client: HomeAssistantClient
) -> None:
    """A gateway's own JSON error, whatever its shape, keeps its status and
    text; a gateway's 502, or a 503 with a body (Core's own 503 is empty), may
    come after it handed the sentence to Core."""
    body = await process_through(gateway_client)

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "may have acted" in body["error"]["suggestion"]
    assert "upstream" in body["error"]["message"]
    assert str(gateway_json) in body["error"]["message"]


@pytest.mark.parametrize("gateway_json", [(200, {})], ids=["empty-200"], indirect=True)
@pytest.mark.usefixtures("gateway_json")
async def test_process_through_a_proxy_answering_without_a_response_may_have_acted(
    gateway_client: HomeAssistantClient,
) -> None:
    body = await process_through(gateway_client)

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["error"]["message"] == "Unexpected Assist conversation response"
    assert "may have acted" in body["error"]["suggestion"]


async def test_process_through_a_proxy_that_never_reached_core_has_not_acted(
    gateway: Gateway, gateway_client: HomeAssistantClient
) -> None:
    """Cloudflare answers 521 when Core refused its connection."""
    gateway.outages.append(521)

    body = await process_through(gateway_client)

    assert gateway.requests == ["POST /api/conversation/process"]
    assert "may have acted" not in str(body)


async def test_process_with_an_agent_slower_than_the_client_may_have_acted(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
) -> None:
    """Core cancels the agent's turn when the client stops waiting,
    possibly after the agent acted."""
    agent.held = asyncio.Event()
    monkeypatch.setattr(core_client.httpx_client, "timeout", httpx.Timeout(0.5))

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="process", sentence="unlock the door", agent_id=agent.agent_id
        )
    )
    agent.held.set()

    assert len(agent.inputs) == 1
    assert body["error"]["code"] == "CONNECTION_TIMEOUT"
    assert "may have acted" in body["error"]["suggestion"]
    assert body["agent_id"] == agent.agent_id


async def test_process_survives_an_agent_that_acts_without_speaking(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    agent.reply = lambda response: response.async_set_results([KITCHEN])

    result = await tool.ha_manage_pipeline(
        action="process", sentence="turn on the kitchen light", agent_id=agent.agent_id
    )

    assert result["success"] is True
    assert result["speech"] is None
    assert result["message"] == "Assist responded with action_done"
