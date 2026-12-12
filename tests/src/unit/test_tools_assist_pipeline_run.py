"""ha_manage_pipeline runs Core's Assist pipelines (``assist_pipeline/run``).

The tool runs on the server's own client connected to a real ``hass`` with
Core's ``assist_pipeline`` and ``conversation`` integrations. A sentence
reaches a conversation agent registered the way an integration does, so every
run event the tool returns is Core's own.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent

from ha_mcp._vendor.websockets.exceptions import ConnectionClosedError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import tools_assist_pipeline
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools
from ha_mcp.tools.tools_service import WS_CALL_SERVICE

from ._assist_pipeline_core import (
    RecordingAgent,
    crashed,
    partly_failed,
    point_pipeline_at,
)
from ._assist_pipeline_core import agent as agent
from ._assist_pipeline_core import agent_pipeline as agent_pipeline
from ._assist_pipeline_core import preferred as preferred
from ._assist_pipeline_core import tool as tool
from ._backup_snapshot_core import spy_on_release
from ._client_spies import sent_messages
from ._command_faults import dropped_on, pooled_socket
from ._tool_errors import rejected_call_body
from ._ws_transport import abort_transport, until

RUN = "assist_pipeline/run"


def _run(pipeline: str | None, text: str = "turn on the light", **extra: Any) -> dict:
    """The data of an intent-to-intent run of ``text``."""
    data = {
        "start_stage": "intent",
        "end_stage": "intent",
        "input": {"text": text},
        **extra,
    }
    if pipeline is not None:
        data["pipeline"] = pipeline
    return data


def _types(result: dict[str, Any]) -> list[str]:
    return [event["type"] for event in result["events"]]


def _cancelled(response: intent.IntentResponse) -> None:
    """An agent cancelled from within, as when a task it awaits (its request
    to an LLM) is cancelled."""
    raise asyncio.CancelledError


# --- what is refused before Home Assistant is asked ---------------------------


@pytest.mark.parametrize(
    "data",
    [
        pytest.param(
            {"start_stage": "stt", "end_stage": "intent", "input": {"sample_rate": 1}},
            id="stt-start",
        ),
        pytest.param(
            {"start_stage": "wake_word", "end_stage": "intent", "input": {}},
            id="wake-word-start",
        ),
        pytest.param({**_run(None), "id": 7}, id="transport-key"),
        pytest.param(_run(None, text="<redacted>"), id="redacted-value"),
    ],
)
async def test_a_run_this_tool_cannot_carry_is_refused_before_core_is_asked(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    data: dict[str, Any],
) -> None:
    """An audio stage would wait for audio this tool cannot send, a transport
    key would replace the run's envelope, and a redacted value would reach Core
    as the redaction marker."""
    socket = await pooled_socket(core_client)
    with sent_messages(core_client) as spy:
        socket.subscribe_command = subscribe = AsyncMock(  # type: ignore[method-assign]
            wraps=socket.subscribe_command
        )
        body = await rejected_call_body(tool.ha_manage_pipeline(command=RUN, data=data))

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    spy.assert_not_awaited()
    subscribe.assert_not_awaited()


async def test_a_run_with_several_input_problems_names_them_all(
    tool: AssistPipelineTools,
) -> None:
    """One refusal, not one round trip per problem."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command=RUN,
            data={
                "start_stage": "wake_word",
                "end_stage": "intent",
                "id": 7,
                "pipeline": "<redacted>",
            },
            listen=5,
        )
    )

    for named in ("listen", "id, type", "at: pipeline", "wake_word"):
        assert named in body["error"]["message"]
    suggestions = body["error"]["suggestions"]
    assert len(suggestions) == 4 and all(suggestions)
    assert "Omit listen." in suggestions
    assert body["command"] == RUN


# --- runs --------------------------------------------------------------------


async def test_a_run_returns_every_event_core_sent(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    assert _types(result) == ["run-start", "intent-start", "intent-end", "run-end"]
    (intent_end,) = [e for e in result["events"] if e["type"] == "intent-end"]
    speech = intent_end["data"]["intent_output"]["response"]["speech"]
    assert speech["plain"]["speech"] == "Turned on the light"
    assert agent.inputs[0].text == "turn on the light"
    assert "warnings" not in result


async def test_a_run_warns_of_targets_that_failed(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    agent.reply = partly_failed

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    (warning,) = result["warnings"]
    assert "light.hallway" in warning
    (end,) = [event for event in result["events"] if event["type"] == "intent-end"]
    response = end["data"]["intent_output"]["response"]
    assert response["data"]["failed"][0]["id"] == "light.hallway"


async def test_a_run_core_ends_with_an_error_returns_it_with_a_hint(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Core ends a run whose agent crashed with an error event, possibly after
    the agent acted."""
    agent.reply = crashed

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    assert "error" in _types(result)
    (warning,) = result["warnings"]
    assert "'intent-failed'" in warning


async def test_a_run_core_timed_out_returns_cores_error(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Core reports its own run timeout after the run's end."""
    agent.held = asyncio.Event()

    result = await tool.ha_manage_pipeline(
        command=RUN, data=_run(agent_pipeline, timeout=1)
    )

    assert _types(result)[-1] == "error"
    assert "'timeout'" in result["warnings"][0]


async def test_a_run_that_ended_without_its_end_stage_says_so(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """An agent cancelled from within, as when a task it awaits (its request
    to an LLM) is cancelled, ends the run with no error Core reports."""

    agent.reply = _cancelled
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 0.1)

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    assert "intent-end" not in _types(result)
    assert len(result["warnings"]) == 1


async def test_a_run_core_refuses_to_start_points_to_the_pipeline_setting(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core stores an agent it does not have and refuses the run."""
    await point_pipeline_at(core_client, agent_pipeline, "conversation.gone")

    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )

    assert body["ha_error_code"] == "intent-not-supported"
    assert "conversation_engine" in body["error"]["suggestion"]
    assert agent.inputs == []


async def test_a_run_of_a_pipeline_core_does_not_have_is_not_found(
    tool: AssistPipelineTools, preferred: str
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run("gone"))
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "assist_pipeline/pipeline/list" in body["error"]["suggestion"]


async def test_a_run_past_the_wait_is_stopped_and_may_have_acted(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The wait bounds the whole run; the release stops it in Core."""
    release = spy_on_release(monkeypatch, await pooled_socket(core_client))
    agent.held = asyncio.Event()
    try:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline), timeout=1)
        )
    finally:
        agent.held.set()

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["status"] == "applied_but_unverified"
    assert _types(body) == ["run-start", "intent-start"]
    assert "timeout=" in str(body["error"]["suggestions"])
    release.assert_awaited_once()


async def test_a_run_past_the_longest_wait_does_not_ask_for_a_longer_one(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The default wait is the longest one the timeout accepts."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_WAIT_MAX_S", 1)
    agent.held = asyncio.Event()
    try:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
        )
    finally:
        agent.held.set()

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert "timeout=" not in str(body["error"]["suggestions"])


async def test_a_run_waits_for_an_agent_slower_than_the_grace(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The grace only starts once the run ended."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 0.1)
    agent.held = asyncio.Event()
    running = asyncio.ensure_future(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )
    try:
        await until(lambda: bool(agent.inputs))
        await asyncio.sleep(0.3)
    finally:
        agent.held.set()
        result = await running

    assert "intent-end" in _types(result)


async def test_a_run_that_ended_keeps_its_events_when_the_connection_closes(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Closed while waiting for Core's error event after run-end, the run
    already ended: its events come back, not an unanswered run."""

    agent.reply = _cancelled
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 30)
    socket = await pooled_socket(core_client)
    running = asyncio.ensure_future(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )
    await until(lambda: bool(agent.inputs))
    await hass.async_block_till_done()
    # Core answers a ping after the run's events so far.
    await socket.send_command("ping")
    abort_transport(socket)
    result = await running

    assert _types(result)[-1] == "run-end"
    assert len(result["warnings"]) == 1


async def test_the_sentence_stays_out_of_the_debug_log(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run, process and match-debug commands, the conversation service,
    Core's intent-start event and the match debug's answer (the slots of a
    match and of a near miss) all carry the sentence, and bug reports attach
    the debug log."""
    caplog.set_level(logging.DEBUG, logger="ha_mcp")
    await tool.ha_manage_pipeline(
        command=RUN, data=_run(agent_pipeline, "unlock the side door")
    )
    for command, data in (
        ("conversation/process", {"text": "unlock the back door"}),
        ("conversation.process", {"text": "unlock the garage door"}),
    ):
        await tool.ha_manage_pipeline(
            command=command, data={**data, "agent_id": agent.agent_id}
        )
    await tool.ha_manage_pipeline(
        command="conversation/agent/homeassistant/debug",
        data={"sentences": ["unlock the cellar door", "broadcast the door is open"]},
    )
    # ha_call_service(return_response=True) goes through the component instead.
    await core_client.send_websocket_message(
        {
            "type": WS_CALL_SERVICE,
            "domain": "conversation",
            "service": "process",
            "service_data": {"text": "unlock the attic door"},
        }
    )

    logged = [r.getMessage() for r in caplog.records if r.name.startswith("ha_mcp")]
    for shown in (
        RUN,
        "conversation/process",
        "'call_service'",
        WS_CALL_SERVICE,
        "debug",
        "intent-start",
    ):
        assert any(shown in line for line in logged), shown
    assert not [line for line in logged if "door" in line]


@pytest.mark.parametrize("ends", ["answered", "failed"])
async def test_a_run_releases_its_subscription(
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
    if ends == "failed":
        agent.reply = crashed
    await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    # A subscription's ID is the ID of the command that opened it.
    (run,) = [
        awaited.args[0]["id"]
        for awaited in sent.await_args_list
        if awaited.args[0]["type"] == RUN
    ]
    release.assert_awaited_once_with(run)


# --- the connection failing ----------------------------------------------------


@pytest.mark.parametrize("closes", ["before-the-answer", "mid-run"])
async def test_a_run_whose_connection_closed_after_sending_may_have_acted(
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
    call = tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    if closes == "before-the-answer":
        with dropped_on(hass, RUN, socket):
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

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["status"] == "applied_but_unverified"
    assert "timeout=" not in str(body["error"]["suggestions"])


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(ConnectionClosedError(None, None), id="closed"),
        pytest.param(OSError("broken pipe"), id="os"),
        pytest.param(TimeoutError(), id="timeout"),
    ],
)
async def test_a_run_whose_send_failed_may_have_acted(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
    failure: Exception,
) -> None:
    """A send that raises cannot tell whether the run left first, and Core
    starts a run once it acknowledged it."""
    socket = await pooled_socket(core_client)
    assert socket.websocket is not None
    monkeypatch.setattr(socket.websocket, "send", AsyncMock(side_effect=failure))

    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )

    assert body["status"] == "applied_but_unverified"
    # Core starts a run once it acknowledged it, so no wait would help.
    assert "timeout=" not in str(body["error"]["suggestions"])
    assert "()" not in body["error"]["message"]


async def test_a_run_never_sent_has_not_acted(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
) -> None:
    """The socket was gone before the run could be written."""
    socket = await pooled_socket(core_client)
    with monkeypatch.context() as gone:
        gone.setattr(socket, "websocket", None)
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
        )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "applied_but_unverified" not in str(body)
