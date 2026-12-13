"""ha_manage_pipeline runs Core's Assist pipelines (``assist_pipeline/run``).

The tool runs on the server's own client connected to a real ``hass`` with
Core's ``assist_pipeline`` and ``conversation`` integrations. A sentence
reaches a conversation agent registered the way an integration does, so every
run event the tool returns is Core's own.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.websockets.exceptions import ConnectionClosedError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_collect import MAX_COLLECTED_EVENTS
from ha_mcp.tools import tools_assist_pipeline
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools
from ha_mcp.utils.usage_logger import get_recent_logs

from ._assist_pipeline_core import (
    RecordingAgent,
    crashed,
    partly_failed,
    update_pipeline,
)
from ._assist_pipeline_core import agent as agent
from ._assist_pipeline_core import agent_pipeline as agent_pipeline
from ._assist_pipeline_core import preferred as preferred
from ._assist_pipeline_core import tool as tool
from ._backup_snapshot_core import spy_on_release
from ._command_faults import dropped_on, pooled_socket
from ._tool_errors import rejected_call_body
from ._ws_transport import abort_transport, until

RUN = "assist_pipeline/run"


def _run(pipeline: str, text: str = "turn on the light", **extra: Any) -> dict:
    """The data of an intent-to-intent run of ``text``."""
    return {
        "start_stage": "intent",
        "end_stage": "intent",
        "input": {"text": text},
        "pipeline": pipeline,
        **extra,
    }


def _types(result: dict[str, Any]) -> list[str]:
    return [event["type"] for event in result["events"]]


def _deltas(events: list[dict[str, Any]]) -> list[Any]:
    """What the agent streamed, as a run's events carry it."""
    return [
        event["data"]["chat_log_delta"]
        for event in events
        if event["type"] == "intent-progress"
    ]


async def _recorded_events(
    tool: AssistPipelineTools, pipeline: str
) -> list[dict[str, Any]]:
    """The events of the pipeline's latest run, read back through the tool."""
    debug, ids = "assist_pipeline/pipeline_debug", {"pipeline_id": pipeline}
    runs = await tool.ha_manage_pipeline(command=f"{debug}/list", data=ids)
    latest = runs["result"]["pipeline_runs"][-1]["pipeline_run_id"]
    run = await tool.ha_manage_pipeline(
        command=f"{debug}/get", data={**ids, "pipeline_run_id": latest}
    )
    return run["result"]["events"]


# --- what is refused before Home Assistant is asked ---------------------------


async def test_a_run_this_tool_cannot_carry_is_refused_with_every_problem_named(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, preferred: str
) -> None:
    """One refusal before Core is asked, not one round trip per problem."""
    socket = await pooled_socket(core_client)
    socket.subscribe_command = subscribe = AsyncMock(  # type: ignore[method-assign]
        wraps=socket.subscribe_command
    )
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command=RUN, data={"id": 7, "pipeline": "<redacted>"}, listen=5
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    subscribe.assert_not_awaited()
    for named in ("listen", "id, type", "at: pipeline"):
        assert named in body["error"]["message"]
    suggestions = body["error"]["suggestions"]
    assert len(suggestions) == 3 and all(suggestions)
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

    assert len(result["warnings"]) == 1
    (end,) = [event for event in result["events"] if event["type"] == "intent-end"]
    response = end["data"]["intent_output"]["response"]
    assert response["data"]["failed"][0]["id"] == "light.hallway"


async def test_a_run_core_ends_with_an_error_does_not_read_as_a_success(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    agent.reply = crashed

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    (error,) = [event for event in result["events"] if event["type"] == "error"]
    assert error["data"]["code"] == "intent-failed"
    (warning,) = result["warnings"]
    assert error["data"]["code"] in warning and error["data"]["message"] in warning


async def test_a_run_core_timed_out_returns_cores_error(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core reports its own run timeout after the run's end; here it also reaches
    the client later than that end."""
    agent.held = asyncio.Event()
    socket = await pooled_socket(core_client)
    assert socket.websocket is not None
    receive = socket.websocket.recv

    async def slow_error() -> str | bytes:
        frame = await receive()
        if (json.loads(frame).get("event") or {}).get("type") == "error":
            await asyncio.sleep(0.1)
        return frame

    monkeypatch.setattr(socket.websocket, "recv", slow_error)

    result = await tool.ha_manage_pipeline(
        command=RUN, data=_run(agent_pipeline, timeout=1)
    )

    assert _types(result)[-1] == "error"
    assert result["events"][-1]["data"]["code"] == "timeout"


@pytest.mark.parametrize("ends", ["answered", "stopped", "disconnected"])
async def test_a_long_run_returns_its_first_and_its_last_events(
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    ends: str,
) -> None:
    """An LLM streams an event per token, after the calls it made and before the
    answer: the events in the middle are left out and counted, and the caller
    learns that Core's debug record of the run still has them."""
    pieces = [{"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS + 5)]
    agent.deltas = [{"role": "assistant"}, *pieces]
    socket = await pooled_socket(core_client)
    call = tool.ha_manage_pipeline(
        command=RUN,
        data=_run(agent_pipeline),
        timeout=1 if ends == "stopped" else None,
    )
    if ends == "answered":
        result = await call
    else:
        agent.held = asyncio.Event()
        # A failure in the group cancels the run and waits for it.
        async with asyncio.TaskGroup() as group:
            running = group.create_task(rejected_call_body(call))
            if ends == "disconnected":
                await until(lambda: bool(agent.inputs))
                # Core answers a ping after the run's events so far.
                await socket.send_command("ping")
                abort_transport(socket)
        result = running.result()

    kept = _deltas(result["events"])
    # run-start, intent-start and the role, then the pieces; Core's two at the end.
    last = 2 if ends == "answered" else 0
    first = MAX_COLLECTED_EVENTS // 2 - 3
    assert _types(result)[:2] == ["run-start", "intent-start"]
    assert len(result["events"]) == MAX_COLLECTED_EVENTS
    assert kept[1:] == pieces[:first] + pieces[-(MAX_COLLECTED_EVENTS // 2 - last) :]
    dropped = 3 + len(pieces) + last - MAX_COLLECTED_EVENTS
    assert result["events_dropped"] == dropped
    told = str(
        result["warnings"] if ends == "answered" else result["error"]["suggestions"]
    )
    assert f"{dropped} events" in told and "debug record" in told
    assert _deltas(await _recorded_events(tool, agent_pipeline)) == agent.deltas


async def test_a_run_core_refuses_to_start_returns_cores_refusal(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core stores an engine it does not have and refuses the run."""
    await update_pipeline(core_client, agent_pipeline, conversation_engine="gone")

    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )

    assert body["ha_error_code"] == "intent-not-supported"
    assert agent.inputs == []


async def test_a_run_of_a_pipeline_core_does_not_have_is_not_found(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run("gone"))
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "assist_pipeline/pipeline/list" in body["error"]["suggestion"]
    assert body["command"] == RUN


async def test_a_run_past_the_wait_is_cancelled_and_may_have_acted(
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The wait bounds the whole run; Core cancels the agent, which is still
    held. An agent can ignore that, so the error does not say the run stopped."""
    agent.held = asyncio.Event()
    try:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline), timeout=1)
        )
        await until(lambda: agent.cancelled)
    finally:
        agent.held.set()

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["status"] == "applied_but_unverified"
    assert _types(body) == ["run-start", "intent-start"]
    assert "may go on" in body["error"]["message"]
    # No events were left out, so the record has nothing on the agent that the
    # answer lacks.
    assert "debug record" not in str(body["error"]["suggestions"])


async def test_a_run_without_a_timeout_gets_the_longest_wait(
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """A slow agent is not cut off at a command's default wait."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_WAIT_MAX_S", 1)
    agent.held = asyncio.Event()
    try:
        async with asyncio.timeout(10):
            body = await rejected_call_body(
                tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
            )
    finally:
        agent.held.set()

    assert body["status"] == "applied_but_unverified"


async def test_the_events_of_a_stopped_run_stay_out_of_the_usage_log(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """The error returns the run's events, which echo the sentence; bug reports
    attach the usage log, which keeps the error."""
    agent.held = asyncio.Event()
    try:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(
                command=RUN,
                data=_run(agent_pipeline, "unlock the side door"),
                timeout=1,
            )
        )
    finally:
        agent.held.set()

    assert "side door" in str(body["events"])
    logged = get_recent_logs(1)[0]
    assert logged["tool_name"] == "ha_manage_pipeline"
    assert "side door" not in str(logged)
    for shown in ("SERVICE_CALL_FAILED", "applied_but_unverified"):
        assert shown in logged["error_message"]


async def test_a_run_that_ended_keeps_its_events_when_the_connection_closes(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
) -> None:
    """Closed while asking for what Core sent after run-end: the run already
    ended, so its events come back, with the warning that one may be missing."""
    socket = await pooled_socket(core_client)
    ping = socket.ping

    async def closing_ping() -> bool:
        abort_transport(socket)
        return await ping()

    monkeypatch.setattr(socket, "ping", closing_ping)

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    assert _types(result)[-1] == "run-end"
    assert len(result["warnings"]) == 1


async def test_a_run_releases_its_subscription(
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
) -> None:
    """Core keeps a subscription for the life of the pooled socket."""
    socket = await pooled_socket(core_client)
    release = spy_on_release(monkeypatch, socket)
    monkeypatch.setattr(
        socket, "send_json_message", AsyncMock(wraps=socket.send_json_message)
    )
    sent = cast(AsyncMock, socket.send_json_message)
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
        try:
            # A failure in the group cancels the run and waits for it.
            async with asyncio.TaskGroup() as group:
                running = group.create_task(rejected_call_body(call))
                await until(lambda: bool(agent.inputs))
                # Core answers a ping after the run's answer and events so far.
                await socket.send_command("ping")
                abort_transport(socket)
        finally:
            agent.held.set()
        body = running.result()

    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["status"] == "applied_but_unverified"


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
