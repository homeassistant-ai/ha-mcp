"""``send_command``, ``send_command_collecting`` and ``send_command_with_event``
against Core's ``websocket_api``, plus the never-sent guards of the subscribing
commands.

Core's answer, rejection or silence reaches the caller as what it is, and a
caller that goes away leaves nothing registered behind it.
"""

from __future__ import annotations

import asyncio
import gc
import logging
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.client import websocket_client
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_collect import MAX_COLLECTED_EVENTS
from ha_mcp.client.websocket_state import WebSocketConnectionState

from ._command_faults import received, unanswered
from ._websocket_client_core import (
    EVENT,
    client_log,
    registered,
    settled,
    short_cleanup,
    stalled_send,
    subscribed,
)
from ._ws_transport import (
    HELD_SCRIPT,
    abort_transport,
    answers_unread,
    close_gate,
    connected_ws,
    open_gate,
    spawned_by,
    until,
)


async def test_a_rejected_command_raises_with_cores_message_and_code(
    core_client: HomeAssistantClient,
) -> None:
    """Routing keys off Core's stable code, the user reads Core's message."""
    async with connected_ws(core_client) as client:
        with pytest.raises(HomeAssistantCommandError) as exc:
            await client.send_command("no_such/command")

    assert str(exc.value) == "Command failed: Unknown command."
    assert exc.value.code == "unknown_command"


async def test_a_rejected_command_with_event_raises_with_cores_message(
    core_client: HomeAssistantClient,
) -> None:
    async with connected_ws(core_client) as client:
        with pytest.raises(HomeAssistantCommandError) as exc:
            await client.send_command_with_event("no_such/command")

    assert str(exc.value) == "Command failed: Unknown command."
    assert exc.value.code == "unknown_command"


async def test_an_event_before_the_result_is_paired_as_the_event(
    core_client: HomeAssistantClient,
) -> None:
    """``render_template`` reports a template warning before its result (#2522).

    Taken for the result, it made the command read as failed with an empty
    error, and the warning was lost.
    """
    async with connected_ws(core_client) as client:
        result, event = await client.send_command_with_event(
            "render_template", template="{{ no_such_var }}", report_errors=True
        )

    assert (result["type"], result["success"]) == ("result", True)
    assert event["event"]["level"] == "WARNING"
    assert "no_such_var" in event["event"]["error"]


async def test_a_cancelled_command_leaves_no_pending_future(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A cancelled caller (a search leg cancelled with its siblings, #2291)
    must not leave an entry that only Core's answer would ever remove."""
    close_gate(hass)
    try:
        async with connected_ws(core_client) as client:
            with registered() as seen:
                command = asyncio.create_task(
                    client.send_command("execute_script", sequence=HELD_SCRIPT)
                )
                # Core answers in order: once ``ping`` is back, the script is held.
                assert await client.ping() is True
            assert await seen.alive() == ["pending"]

            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await command
            del command

            assert await seen.alive() == []
    finally:
        await open_gate(hass)


async def test_a_command_with_event_cancelled_in_its_send_leaves_nothing(
    core_client: HomeAssistantClient,
) -> None:
    """Both the result and the event registration go with the caller."""
    async with connected_ws(core_client) as client:
        with registered() as seen, answers_unread(client):
            with stalled_send(client) as written:
                command = asyncio.create_task(
                    client.send_command_with_event("subscribe_events", event_type=EVENT)
                )
                await written.wait()
                assert await seen.alive() == ["pending", "event"]
                command.cancel()
                with pytest.raises(asyncio.CancelledError):
                    _ = await command
            del command

            assert await seen.alive() == []


async def test_collected_events_come_back_and_cores_subscription_is_released(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Events within the listen window come back, the newest kept past the
    cap; the release finds the subscription the command held, and drops it."""
    async with connected_ws(core_client) as client:
        with registered() as seen:
            command = asyncio.create_task(
                client.send_command_collecting("subscribe_events", 1, event_type=EVENT)
            )
            await until(lambda: subscribed(hass) == 1)
            for n in range(MAX_COLLECTED_EVENTS + 1):
                hass.bus.async_fire(EVENT, {"n": n})
            out = await command
        del command
        assert await seen.alive() == []

    assert [event["data"]["n"] for event in out["events"]] == list(
        range(1, MAX_COLLECTED_EVENTS + 1)
    )
    assert (out["events_dropped"], out["held_subscription"]) == (1, True)
    assert subscribed(hass) == 0


async def test_a_dropped_connection_ends_the_listen_window_with_the_events_so_far(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core accepted the command; the drop must not turn that into a failure,
    and the release, impossible now, is reported as unconfirmed."""
    async with connected_ws(core_client) as client:
        command = asyncio.create_task(
            client.send_command_collecting("subscribe_events", 30, event_type=EVENT)
        )
        await until(lambda: subscribed(hass) == 1)
        hass.bus.async_fire(EVENT, {"n": 0})
        await asyncio.sleep(0.1)
        abort_transport(client)
        async with asyncio.timeout(5):
            out = await command

    assert out["success"] is True
    assert [event["data"]["n"] for event in out["events"]] == [0]
    assert out["held_subscription"] is None


async def test_a_release_without_an_answer_is_tried_again(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core holds the release past the client's wait; the client sends it once
    more, the reply says the release was not confirmed, and Core drops the
    subscription once it answers."""
    async with connected_ws(core_client) as client:
        with received(hass, "unsubscribe_events") as core:
            async with unanswered(hass, "unsubscribe_events", monkeypatch):
                out = await client.send_command_collecting(
                    "subscribe_events", 0, event_type=EVENT
                )
            await until(lambda: subscribed(hass) == 0)

    assert out["held_subscription"] is None
    assert len(core["unsubscribe_events"]) == 2
    assert [
        r.levelno
        for r in caplog.records
        if r.name == "ha_mcp.client.websocket_collect"
        and "got no answer, retrying once" in r.getMessage()
    ] == [logging.WARNING]


async def test_a_command_holding_no_subscription_says_so(
    core_client: HomeAssistantClient,
) -> None:
    async with connected_ws(core_client) as client:
        out = await client.send_command_collecting("get_config", 0)

    assert out["success"] is True
    assert (out["events"], out["held_subscription"]) == ([], False)


async def test_a_collecting_command_cancelled_in_its_send_releases_cores_subscription(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The frame is on the wire, so Core may hold the subscription the command
    opened, and the caller never gets the answer the release waits for."""
    short_cleanup(monkeypatch)
    async with connected_ws(core_client) as client:
        with spawned_by(client) as spawned:
            with stalled_send(client) as written:
                command = asyncio.create_task(
                    client.send_command_collecting(
                        "subscribe_events", 0, event_type=EVENT
                    )
                )
                await written.wait()
                await until(lambda: subscribed(hass) == 1)
                command.cancel()
                with pytest.raises(asyncio.CancelledError):
                    _ = await command

            await until(lambda: subscribed(hass) == 0)
            await settled(client, spawned)


async def test_a_collecting_command_cancelled_awaiting_its_answer_releases_at_once(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core's answer is still unread when the caller goes away: the release
    goes out then, not when the answer is read later."""
    short_cleanup(monkeypatch)
    async with connected_ws(core_client) as client:
        with spawned_by(client) as spawned:
            with answers_unread(client):
                command = asyncio.create_task(
                    client.send_command_collecting(
                        "subscribe_events", 0, event_type=EVENT
                    )
                )
                await until(lambda: subscribed(hass) == 1)
                command.cancel()
                with pytest.raises(asyncio.CancelledError):
                    _ = await command
                await until(lambda: subscribed(hass) == 0)
            await settled(client, spawned)


@pytest.mark.parametrize("unanswered", ["cancelled_in_send", "timed_out"])
async def test_a_collecting_command_left_unanswered_releases_on_a_late_answer(
    unanswered: str,
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core answers only after the release found nothing to drop; its late
    answer starts another release, for a subscription Core opened by then."""
    short_cleanup(monkeypatch)
    close_gate(hass)
    try:
        async with connected_ws(core_client) as client:
            with registered() as seen:
                send = client.send_command_collecting(
                    "execute_script", 0, sequence=HELD_SCRIPT, _wait_timeout=0.05
                )
                if unanswered == "timed_out":
                    with pytest.raises(HomeAssistantCommandTimeout):
                        _ = await send
                else:
                    with stalled_send(client) as written:
                        command = asyncio.create_task(send)
                        await written.wait()
                        command.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            _ = await command
                    del command
                del send
            assert await seen.alive() == []

            with spawned_by(client) as spawned:
                await open_gate(hass)
                await settled(client, spawned)
                assert spawned.tasks, "the late answer released nothing"
    finally:
        await open_gate(hass)


async def test_a_late_failure_of_an_unanswered_command_is_logged(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The caller was told the command may have been applied; Core's error,
    once it comes, is logged with the command it belongs to."""
    short_cleanup(monkeypatch)
    close_gate(hass)
    try:
        async with connected_ws(core_client) as client:
            with pytest.raises(HomeAssistantCommandTimeout):
                await client.send_command_collecting(
                    "execute_script",
                    0,
                    sequence=[*HELD_SCRIPT, {"action": "no_such.action"}],
                    _wait_timeout=0.05,
                )
            with spawned_by(client) as spawned:
                await open_gate(hass)
                await settled(client, spawned)

        assert client_log(caplog, "Late answer to execute_script") == [logging.WARNING]
    finally:
        await open_gate(hass)


async def test_a_late_refusal_is_logged_without_the_refused_value(
    core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    """The value can be a secret, and this line shows at the default log level."""
    async with connected_ws(core_client) as client:
        with answers_unread(client), pytest.raises(HomeAssistantCommandTimeout):
            await client.send_command_collecting(
                "subscribe_events", 0, event_type=8642975, _wait_timeout=0.05
            )
        assert await client.ping() is True

    (late,) = [
        record.getMessage()
        for record in caplog.records
        if "Late answer to subscribe_events" in record.getMessage()
    ]
    assert "invalid_format" in late and "'success': False" in late
    assert "8642975" not in late


async def test_a_command_with_event_cancelled_awaiting_its_event_leaves_nothing(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Once the caller is gone no event will ever claim the registration."""
    async with connected_ws(core_client) as client:
        with registered() as seen:
            command = asyncio.create_task(
                client.send_command_with_event("subscribe_events", event_type=EVENT)
            )
            await until(lambda: subscribed(hass) == 1)
            # Answered in order: the command has its result and waits for
            # the event.
            assert await client.ping() is True
            result = seen.pending[0]()
            assert result is not None and result.done()
            del result

            command.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await command
            del command

            assert await seen.alive() == []


async def test_a_failed_send_raises_the_original_error_not_never_sent(
    core_client: HomeAssistantClient,
) -> None:
    """Bytes may be on the wire when the send fails, so a write consumer must
    treat it as ambiguous, never as safely retryable."""
    boom = ConnectionResetError("frame write dropped mid-send")
    async with connected_ws(core_client) as client:
        assert client.websocket is not None
        with (
            registered() as seen,
            patch.object(client.websocket, "send", side_effect=boom),
            pytest.raises(ConnectionResetError) as exc,
        ):
            await client.send_command("ping")
        raised = exc.value
        del exc

        assert raised is boom
        assert not isinstance(raised, HomeAssistantCommandNotSent)
        del raised, boom
        assert await seen.alive() == []


async def test_a_command_on_a_closed_socket_is_never_sent(
    core_client: HomeAssistantClient,
) -> None:
    """The one provably-never-sent case, which a write consumer may retry."""
    async with connected_ws(core_client) as client:
        pass

    with pytest.raises(HomeAssistantCommandNotSent):
        await client.send_command("ping")
    with pytest.raises(HomeAssistantCommandNotSent):
        await client.send_command_collecting("ping", 0)
    with pytest.raises(HomeAssistantCommandNotSent):
        await client.subscribe_command("ping")
    with pytest.raises(HomeAssistantCommandNotSent):
        await client.send_command_with_event("ping")
    with pytest.raises(HomeAssistantCommandNotSent):
        await client.subscribe_events("state_changed")


@pytest.mark.parametrize(
    "send",
    [
        "send_command",
        "subscribe_command",
        "subscribe_events",
        "send_command_with_event",
    ],
)
async def test_a_command_left_without_a_socket_is_never_sent(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch, send: str
) -> None:
    """The readiness check passed, but a disconnect took the socket while the
    command waited to send: nothing went out, and nothing is left registered
    to keep the connection out of the pool's eviction."""
    async with connected_ws(core_client) as client:
        with monkeypatch.context() as gone:
            gone.setattr(client, "websocket", None)
            with pytest.raises(HomeAssistantCommandNotSent):
                await getattr(client, send)("ping")
        assert not client.in_use


async def test_an_explicit_wait_replaces_the_default(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long add-on install passes its own wait; capped at the default, the
    client gave up on an install that was still running.

    Core refuses unknown fields, so the ping also shows ``_wait_timeout``
    stays out of the command.
    """
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0)
    async with connected_ws(core_client) as client:
        answer = await client.send_command("ping", _wait_timeout=5)

    assert answer == {"success": True, "type": "pong"}


async def test_a_command_without_a_wait_gives_up_at_the_default(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0)
    async with connected_ws(core_client) as client:
        with pytest.raises(HomeAssistantCommandTimeout):
            await client.send_command("ping")


@pytest.mark.parametrize(
    ("method", "options"),
    [
        ("send_command", ()),
        ("send_command_collecting", (0,)),
        ("subscribe_command", ()),
    ],
)
@pytest.mark.parametrize("field", ["command_type", "listen", "wait_timeout", "self"])
async def test_a_command_field_named_like_a_client_option_is_sent(
    core_client: HomeAssistantClient, method: str, options: tuple[int, ...], field: str
) -> None:
    """Only the underscored control keyword is the client's; Core refuses the
    field here, which shows it arrived."""
    async with connected_ws(core_client) as client:
        with pytest.raises(HomeAssistantCommandError) as exc:
            await getattr(client, method)("ping", *options, **{field: 99})

    assert exc.value.code == "invalid_format"
    assert f"'{field}': 99" in str(exc.value)


@pytest.mark.parametrize("kind", ["pending_request", "event_response"])
async def test_dropping_a_failed_future_retrieves_its_exception(kind: str) -> None:
    """A connection drop fails every registered future; dropped unread, each
    logs an ERROR "Future exception was never retrieved" at collection."""
    loop = asyncio.get_running_loop()
    previous_handler = loop.get_exception_handler()
    reported: list[dict[str, Any]] = []
    loop.set_exception_handler(lambda _loop, context: reported.append(context))
    try:
        state = WebSocketConnectionState()
        failed = getattr(state, f"register_{kind}")(7)
        failed.set_exception(HomeAssistantConnectionError("connection went away"))
        del failed
        getattr(state, f"cancel_{kind}")(7)
        gc.collect()
    finally:
        loop.set_exception_handler(previous_handler)

    assert getattr(state, f"resolve_{kind}")(7) is None
    assert not [c for c in reported if "never retrieved" in str(c.get("message"))]


async def test_dropping_an_already_cancelled_future_does_not_raise() -> None:
    """The cleanup runs while a cancellation unwinds; reading a cancelled
    future's exception there would raise out of it."""
    state = WebSocketConnectionState()
    state.register_pending_request(7).cancel()
    state.register_event_response(11).cancel()

    state.cancel_pending_request(7)
    state.cancel_event_response(11)

    assert state.resolve_pending_request(7) is None
    assert state.resolve_event_response(11) is None
