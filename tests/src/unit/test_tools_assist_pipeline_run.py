"""ha_manage_pipeline runs Core's Assist pipelines (``assist_pipeline/run``).

The tool runs on the server's own client connected to a real ``hass`` with
Core's ``assist_pipeline`` and ``conversation`` integrations. A sentence
reaches a conversation agent registered the way an integration does, so every
run event the tool returns is Core's own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterable
from typing import Any, ClassVar, cast
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
    SpeechToTextEntity,
)
from homeassistant.components.stt.const import DATA_COMPONENT as STT_COMPONENT
from homeassistant.components.tts import TextToSpeechEntity
from homeassistant.components.tts.const import DATA_COMPONENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent, llm

from ha_mcp._vendor.websockets.exceptions import ConnectionClosedError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_collect import MAX_COLLECTED_EVENTS
from ha_mcp.tools import tools_assist_pipeline
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools
from ha_mcp.tools.tools_service import WS_CALL_SERVICE
from ha_mcp.utils.usage_logger import get_recent_logs

from ._assist_pipeline_core import (
    KITCHEN,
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
from ._client_spies import sent_messages
from ._command_faults import dropped_on, pooled_socket, unanswered
from ._component_frames import older_component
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


class _Ear(SpeechToTextEntity):
    """A speech engine that listens until the audio ends, or is cancelled."""

    def __init__(self, cancelled: bool) -> None:
        self._cancelled = cancelled

    _attr_unique_id = "ear"
    _attr_name = "Ear"
    supported_languages: ClassVar = ["en"]
    supported_formats: ClassVar = [AudioFormats.WAV]
    supported_codecs: ClassVar = [AudioCodecs.PCM]
    supported_bit_rates: ClassVar = [AudioBitRates.BITRATE_16]
    supported_sample_rates: ClassVar = [AudioSampleRates.SAMPLERATE_16000]
    supported_channels: ClassVar = [AudioChannels.CHANNEL_MONO]

    async def async_process_audio_stream(
        self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]
    ) -> SpeechResult:
        if self._cancelled:
            raise asyncio.CancelledError
        async for _ in stream:
            pass
        return SpeechResult(None, SpeechResultState.ERROR)


def _types(result: dict[str, Any]) -> list[str]:
    return [event["type"] for event in result["events"]]


def _cancelled(response: intent.IntentResponse) -> None:
    """An agent cancelled from within, as when a task it awaits (its request
    to an LLM) is cancelled."""
    raise asyncio.CancelledError


# --- what is refused before Home Assistant is asked ---------------------------


async def test_a_run_this_tool_cannot_carry_is_refused_with_every_problem_named(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """One refusal before Core is asked, not one round trip per problem."""
    socket = await pooled_socket(component_core_client)
    with sent_messages(component_core_client) as spy:
        socket.subscribe_command = subscribe = AsyncMock(  # type: ignore[method-assign]
            wraps=socket.subscribe_command
        )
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

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    # Only the component was asked, for the stages that wait for audio.
    assert [call.args[0]["type"] for call in spy.await_args_list] == [
        "ha_mcp_tools/assist_run"
    ]
    subscribe.assert_not_awaited()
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
    assert "'intent-failed'" in warning and "may have acted" in warning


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


async def test_a_run_that_ended_with_a_stage_unfinished_says_so(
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
    (warning,) = result["warnings"]
    assert "may have acted" in warning


class _Voice(TextToSpeechEntity):
    _attr_unique_id = "voice"
    _attr_name = "Voice"
    _attr_default_language = "en"

    def __init__(self) -> None:
        self._attr_supported_languages = ["en"]


def _silent(response: intent.IntentResponse) -> None:
    """An agent that acted and has nothing to say."""
    response.async_set_results([KITCHEN])


async def test_a_run_whose_answer_has_no_speech_is_complete(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core skips the tts stage then: the run neither waits for its end nor
    reads as one that may have acted."""
    monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 60)
    await hass.data[DATA_COMPONENT].async_add_entities([_Voice()])
    await update_pipeline(
        core_client, agent_pipeline, tts_engine="tts.voice", tts_language="en"
    )
    agent.reply = _silent

    async with asyncio.timeout(10):
        result = await tool.ha_manage_pipeline(
            command=RUN, data=_run(agent_pipeline, end_stage="tts")
        )

    assert _types(result) == ["run-start", "intent-start", "intent-end", "run-end"]
    assert "warnings" not in result


async def test_a_run_that_only_speaks_a_text_needs_no_component(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent_pipeline: str,
) -> None:
    """It asks no agent and waits for no audio, so there is nothing to warn of."""
    await hass.data[DATA_COMPONENT].async_add_entities([_Voice()])
    await update_pipeline(
        core_client, agent_pipeline, tts_engine="tts.voice", tts_language="en"
    )

    result = await tool.ha_manage_pipeline(
        command=RUN, data=_run(agent_pipeline, start_stage="tts", end_stage="tts")
    )

    assert _types(result) == ["run-start", "tts-start", "tts-end", "run-end"]
    assert "warnings" not in result


@pytest.mark.parametrize("ends", ["answered", "stopped", "disconnected"])
async def test_a_streamed_answer_loses_only_its_oldest_text(
    component_core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    ends: str,
) -> None:
    """An LLM streams an event per token: the oldest are left out and counted.
    What the agent did stays, also when its text comes in the same piece, as
    nothing else in the run tells it."""
    pieces = [{"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS + 5)]
    pieces[0]["thinking_content"] = "One moment"
    agent.deltas = [
        {"role": "assistant"},
        {
            "content": "Unlocking",
            "tool_calls": [
                llm.ToolInput("unlock", {"name": "Side door"}, id="1", external=True)
            ],
        },
        {
            "role": "tool_result",
            "tool_call_id": "1",
            "tool_name": "unlock",
            "result": llm.ToolResult(data={"unlocked": True}),
        },
        {"role": "assistant"},
        *pieces,
    ]
    socket = await pooled_socket(component_core_client)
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

    deltas = [
        event["data"]["chat_log_delta"]
        for event in result["events"]
        if event["type"] == "intent-progress"
    ]
    assert deltas[-MAX_COLLECTED_EVENTS:] == pieces[5:]
    assert result["progress_events_dropped"] == 5
    (called,) = [delta["tool_calls"] for delta in deltas if "tool_calls" in delta]
    assert called[0]["tool_args"] == {"name": "Side door"}
    assert [d["role"] for d in deltas if "role" in d] == [
        "assistant",
        "tool_result",
        "assistant",
    ]


async def test_without_the_component_a_long_answer_keeps_all_its_text(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Which fields hold text is the component's to say; the warning names it."""
    pieces = [{"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS + 5)]
    agent.deltas = [{"role": "assistant"}, *pieces]

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    assert "progress_events_dropped" not in result
    assert _types(result).count("intent-progress") == len(pieces) + 1
    (warning,) = result["warnings"]
    assert "No ha_mcp_tools component answered" in warning
    assert "streamed text" in warning


@pytest.mark.legacy_component_fallback
async def test_an_outdated_component_is_named_where_its_part_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    component_core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The setting sends the run on without it: update the component, not
    install it."""
    older_component(monkeypatch, "assist_run")
    agent.deltas = [
        {"role": "assistant"},
        *({"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS)),
    ]

    result = await tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))

    (warning,) = result["warnings"]
    assert "outdated" in warning


@pytest.mark.parametrize(
    "fallback",
    [
        pytest.param(True, marks=pytest.mark.legacy_component_fallback, id="on"),
        pytest.param(False, id="off"),
    ],
)
async def test_a_component_that_gives_no_answer_is_a_failing_one(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
    fallback: bool,
) -> None:
    """With the setting on, the run goes out without the component's part; with
    it off, the run is not sent."""
    agent.deltas = [
        {"role": "assistant"},
        *({"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS)),
    ]
    call = tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    socket = await pooled_socket(component_core_client)
    with dropped_on(hass, "ha_mcp_tools/assist_run", socket):
        if fallback:
            (warning,) = (await call)["warnings"]
            assert "failed its command" in warning
        else:
            body = await rejected_call_body(call)
            assert body["component_path"] == "ha_mcp_tools/assist_run"
            assert "the run was not sent" in body["error"]["message"]
    assert bool(agent.inputs) is fallback


async def test_a_component_that_takes_too_long_is_a_timeout(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    async with unanswered(hass, "ha_mcp_tools/assist_run", monkeypatch):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
        )

    assert body["error"]["code"] == "CONNECTION_TIMEOUT"
    assert "the run was not sent" in body["error"]["message"]
    assert not agent.inputs


async def test_a_token_the_component_refuses_still_runs_a_pipeline(
    component_core_client: HomeAssistantClient,
    read_only_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """Core runs a pipeline for every user, the component serves administrators."""
    pieces = [{"content": f"word{n} "} for n in range(MAX_COLLECTED_EVENTS + 5)]
    agent.deltas = [{"role": "assistant"}, *pieces]

    result = await AssistPipelineTools(read_only_client).ha_manage_pipeline(
        command=RUN, data=_run(agent_pipeline)
    )

    assert _types(result).count("intent-progress") == len(pieces) + 1
    (warning,) = result["warnings"]
    assert "administrators only" in warning


@pytest.mark.parametrize(
    ("cancelled", "said"), [(False, "'timeout'"), (True, "without an error")]
)
async def test_a_run_that_waited_for_audio_did_not_ask_the_agent(
    monkeypatch: pytest.MonkeyPatch,
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
    cancelled: bool,
    said: str,
) -> None:
    """Without the component such a run reaches Core, which times it out, or
    ends it without an error when the speech engine is cancelled."""
    if cancelled:
        monkeypatch.setattr(tools_assist_pipeline, "RUN_GRACE_S", 0.1)
    await hass.data[STT_COMPONENT].async_add_entities([_Ear(cancelled)])
    await update_pipeline(
        core_client, agent_pipeline, stt_engine="stt.ear", stt_language="en"
    )

    result = await tool.ha_manage_pipeline(
        command=RUN,
        data=_run(
            agent_pipeline, start_stage="stt", input={"sample_rate": 16000}, timeout=1
        ),
    )

    assert agent.inputs == []
    ended, without_component = result["warnings"]
    assert said in ended and "may have acted" not in ended
    assert "waiting for audio" in without_component


@pytest.mark.parametrize(
    ("setting", "stage", "named"),
    [
        ("conversation_engine", "intent", ("conversation_engine", "/agent/list")),
        ("tts_engine", "tts", ("tts/engine/list",)),
    ],
)
async def test_a_run_core_refuses_to_start_points_to_the_engines(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
    setting: str,
    stage: str,
    named: tuple[str, ...],
) -> None:
    """Core stores an engine it does not have and refuses the run; the engines
    are another integration's."""
    await update_pipeline(
        component_core_client,
        agent_pipeline,
        **{"tts_language": "en", setting: "gone"},
    )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command=RUN, data={**_run(agent_pipeline), "end_stage": stage}
        )
    )

    assert body["ha_error_code"] == f"{stage}-not-supported"
    for name in named:
        assert name in str(body["error"]["suggestions"])
    assert agent.inputs == []


async def test_without_the_component_a_refused_run_says_once_why_no_listing(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
) -> None:
    """The run's own integration and its engines' miss it for the same reason."""
    await update_pipeline(core_client, agent_pipeline, conversation_engine="gone")

    body = await rejected_call_body(
        tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
    )

    assert str(body["error"]).count("No ha_mcp_tools component answered") == 1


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
    assert "timeout=" in str(body["error"]["suggestions"])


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
    for shown in ("SERVICE_CALL_FAILED", "applied_but_unverified", "intent-start"):
        assert shown in logged["error_message"]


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
    # A failure in the group cancels the run and waits for it.
    async with asyncio.TaskGroup() as group:
        running = group.create_task(
            tool.ha_manage_pipeline(command=RUN, data=_run(agent_pipeline))
        )
        await until(lambda: bool(agent.inputs))
        await hass.async_block_till_done()
        # Core answers a ping after the run's events so far.
        await socket.send_command("ping")
        abort_transport(socket)
    result = running.result()

    assert _types(result)[-1] == "run-end"
    assert len(result["warnings"]) == 1


async def test_the_sentence_stays_out_of_the_debug_log(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The run, process and match-debug commands, the services that take speech,
    Core's intent-start event, the agent's answer and the match debug's answer
    (the slots of a match and of a near miss) all carry speech, and bug reports
    attach the debug log."""
    caplog.set_level(logging.DEBUG, logger="ha_mcp")
    agent.reply = lambda response: response.async_set_speech("The door is open")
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
    answered = await component_core_client.send_websocket_message(
        {
            "type": WS_CALL_SERVICE,
            "domain": "conversation",
            "service": "process",
            "service_data": {
                "text": "unlock the attic door",
                "agent_id": agent.agent_id,
            },
            "return_response": True,
        }
    )
    assert answered["success"]
    # Logged before Core refuses the call.
    for service, speech in (
        ("assist_satellite.announce", "message"),
        ("assist_satellite.start_conversation", "start_message"),
        ("assist_satellite.start_conversation", "extra_system_prompt"),
        ("assist_satellite.ask_question", "question"),
        ("tts.speak", "message"),
    ):
        await rejected_call_body(
            tool.ha_manage_pipeline(command=service, data={speech: "Close the door"})
        )

    logged = [r.getMessage() for r in caplog.records if r.name.startswith("ha_mcp")]
    for shown in (
        RUN,
        "conversation/process",
        "'type': 'call_service'",
        WS_CALL_SERVICE,
        "debug",
        "intent-start",
    ):
        assert any(shown in line for line in logged), shown
    assert not [line for line in logged if "door" in line]
    # Only the log's copy of a frame is masked, not what Core receives.
    assert "unlock the garage door" in [said.text for said in agent.inputs]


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
