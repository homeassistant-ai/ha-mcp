"""The client's own connection: what it logs of received frames, and a
connect that is cancelled before Core has let it in."""

from __future__ import annotations

import asyncio
import logging
from typing import Any, cast

import pytest
from homeassistant.components.conversation.chat_log import (
    AssistantContent,
    Content,
    SystemContent,
    ToolResultContent,
    UserContent,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.llm import ToolInput, ToolResult

from ha_mcp._vendor.websockets.protocol import State
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient

from ._websocket_client_core import WS_LOGGER, held_auth
from ._ws_transport import connected_ws, until

APPROVAL = "ha_mcp_approval_response"


async def _dispatched_and_logged(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
    data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fire ``data`` as an approval response; what the handler got, and the
    frame as the client logged it."""
    caplog.set_level(logging.DEBUG, logger=WS_LOGGER)
    seen: list[dict[str, Any]] = []

    async def handler(event: dict[str, Any]) -> None:
        seen.append(event)

    async with connected_ws(core_client) as client:
        client.add_event_handler(APPROVAL, handler)
        await client.subscribe_events(APPROVAL)
        hass.bus.async_fire(APPROVAL, data)
        await until(lambda: bool(seen))

    logged = []
    for record in caplog.records:
        if record.name != WS_LOGGER or record.msg != "WebSocket %s: %s":
            continue
        direction, frame = cast(tuple[str, Any], record.args)
        event = frame.get("event", {})
        if direction == "received" and event.get("event_type") == APPROVAL:
            logged.append(frame)
    return seen[0]["data"], logged


async def test_an_approval_pin_reaches_the_handler_but_not_the_debug_log(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With debug logging on to diagnose something else, the user's approval
    PIN would land in Home Assistant's log in clear text (#2502); the handler
    still needs it, or nothing could verify it."""
    data = {"token": "tok-123", "decision": "approve", "pin": "2468"}

    dispatched, logged = await _dispatched_and_logged(hass, core_client, caplog, data)

    assert dispatched == data
    (frame,) = logged
    assert frame["event"]["data"] == {
        "token": "tok-123",
        "decision": "approve",
        "pin": "<redacted>",
    }
    assert not [
        r for r in caplog.records if r.name == WS_LOGGER and "2468" in r.getMessage()
    ]


async def test_a_pin_is_redacted_at_any_depth_and_in_any_case(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An automation is free to nest the field or spell it ``PIN``; everything
    else stays in the log line, which is there to diagnose."""
    data = {"a": 1, "nested": {"pin": "2468", "keep": ["x", {"PIN": "1234"}]}}

    dispatched, logged = await _dispatched_and_logged(hass, core_client, caplog, data)

    assert dispatched == data
    (frame,) = logged
    assert frame["event"]["data"] == {
        "a": 1,
        "nested": {"pin": "<redacted>", "keep": ["x", {"PIN": "<redacted>"}]},
    }


async def test_the_words_of_an_assist_run_stay_out_of_the_debug_log(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Assist's intent-start event carries the typed sentence, its stt-end
    event the transcript of a spoken one and its tts-start event the text to
    speak, also in a stored run read back."""
    data = {
        "intent_input": "unlock the side door",
        "stt_output": {"text": "unlock the side door"},
        "tts_input": "the side door is unlocked",
    }

    dispatched, logged = await _dispatched_and_logged(hass, core_client, caplog, data)

    assert dispatched == data
    (frame,) = logged
    assert frame["event"]["data"] == dict.fromkeys(data, "<redacted>")


async def test_a_chat_log_stays_out_of_the_debug_log(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A chat log holds the whole conversation: what the user said, answers
    quoting it and the tool calls made from it. Core sends it to a chat log
    subscription, the agent's part of it during a run, and its answer at the
    end; an asked satellite answers with the sentence it heard. Another frame's
    ``role`` is left alone, whatever its type."""
    messages: list[Content] = [
        SystemContent(content="The side door is a lock"),
        UserContent(content="unlock the side door"),
        AssistantContent(
            agent_id="agent",
            content="The side door is unlocked",
            thinking_content="they mean the side door",
            tool_calls=[ToolInput("unlock", {"name": "side door"})],
        ),
        ToolResultContent(
            agent_id="agent",
            tool_call_id="call",
            tool_name="unlock",
            result=ToolResult(data={"unlocked": "side door"}),
        ),
    ]
    data = {
        "chat_log": {"content": [message.as_dict() for message in messages]},
        "chat_log_delta": {"content": "The side door"},
        "response": {
            "speech": {"plain": {"speech": "The side door is unlocked"}},
            "speech_slots": {"door": "side door"},
            "reprompt": {"plain": {"reprompt": "Which side door?"}},
        },
        "answer": {"id": None, "sentence": "the side door", "slots": {}},
        "node": {"role": "router"},
        "fields": {"role": {"name": "Role"}},
    }

    dispatched, logged = await _dispatched_and_logged(hass, core_client, caplog, data)

    assert dispatched["response"] == data["response"]
    (frame,) = logged
    assert frame["event"]["data"] == {
        "chat_log": {"content": ["<redacted>"] * 4},
        "chat_log_delta": "<redacted>",
        "response": {
            "speech": "<redacted>",
            "speech_slots": "<redacted>",
            "reprompt": "<redacted>",
        },
        "answer": {"id": None, "sentence": "<redacted>", "slots": "<redacted>"},
        "node": {"role": "router"},
        "fields": {"role": {"name": "Role"}},
    }


async def test_debug_logging_everywhere_still_logs_only_the_masked_copy(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """``LOG_LEVEL=DEBUG`` sets the root logger, which the vendored websockets
    client would follow: it logs the handshake headers, the token among them,
    and a preview of every raw frame, past the masking above."""
    caplog.set_level(logging.DEBUG)
    data = {"intent_input": "unlock the side door"}

    dispatched, logged = await _dispatched_and_logged(hass, core_client, caplog, data)

    assert dispatched == data
    assert logged
    # Core runs in this process too; its own log is Home Assistant's to configure.
    ours = [r for r in caplog.records if not r.name.startswith("homeassistant")]
    text = "\n".join(record.getMessage() for record in ours)
    assert core_client.token not in text
    assert not [r for r in ours if r.msg in ("< %s", "> %s")]


async def test_a_connect_cancelled_during_login_closes_socket_and_reader(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool takes a client only once ``connect`` returned, so nothing else
    would ever close what an abandoned connect opened."""
    client = HomeAssistantWebSocketClient(
        core_client.base_url, core_client.token, verify_ssl=False
    )
    async with held_auth(monkeypatch) as held:
        connect = asyncio.create_task(client.connect())
        await held.arrived.wait()
        websocket, reader = client.websocket, client.background_task
        assert websocket is not None and reader is not None

        connect.cancel()
        # Core answers the login and goes back to reading, so it answers the
        # client's close.
        held.release.set()
        with pytest.raises(asyncio.CancelledError):
            _ = await connect

    assert websocket.state is State.CLOSED
    assert reader.done()


async def test_a_cancelled_connect_does_not_close_the_next_connect(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its cleanup acts on its own socket. Run later, a cleanup that read the
    client's state when it ran closed the next attempt's socket and left its
    own open."""
    client = HomeAssistantWebSocketClient(
        core_client.base_url, core_client.token, verify_ssl=False
    )
    async with held_auth(monkeypatch, first_only=True) as held:
        first = asyncio.create_task(client.connect())
        await held.arrived.wait()
        first_socket = client.websocket
        assert first_socket is not None
        first.cancel()
        held.release.set()
        with pytest.raises(asyncio.CancelledError):
            _ = await first

        try:
            assert await client.connect() is True
            second_socket = client.websocket
            assert second_socket is not None

            await asyncio.sleep(0)
            assert first_socket.state is State.CLOSED
            assert second_socket.state is State.OPEN
            assert client.is_connected
        finally:
            await client.disconnect()
