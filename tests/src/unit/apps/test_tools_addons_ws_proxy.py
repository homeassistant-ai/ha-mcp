"""``ha_manage_app``'s WebSocket proxy to an app's WebSocket API.

The target app (``_tools_addons_core.py``) sends frames and closes, stays open
and answers what it receives, speaks only a subprotocol, or refuses the
handshake. Each test checks the route the connection took, what reached the app
(headers, cookies, the frames ``send_messages`` queues) and what the tool
returns: text and binary frames parsed and cleaned, why collection stopped,
the window ``message_offset`` / ``message_limit`` select, the elision of long
config dumps, ``python_transform``, and the error for a refused, slow or
dropped connection. Waits are passed by moving Core's clock, not sat through.
A call that stops collecting early runs inside the app, and leaves fewer frames
unread than the client buffers: Core's ingress proxy never answers a close the
client starts, and a full buffer stops the client reading the end of the
connection, either of which makes the call sit out its close timeout.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from aiohasupervisor.models import AddonState
from homeassistant.core import HomeAssistant

from .._core_client import routed_client as routed_client
from .._tool_errors import rejected_call_body
from .._tools_addons_core import (
    SLUG,
    TEXT_LIMIT,
    Route,
    armed,
    call_tool,
    manage,
    outwait,
    timers,
)
from .._tools_addons_core import app_route as app_route
from .._tools_addons_core import bridge_route as bridge_route
from .._tools_addons_core import core_route as core_route
from .._tools_addons_core import core_supervisor as core_supervisor
from .._tools_addons_core import supervisor as supervisor
from .._tools_addons_core import target_app as target_app

YAML = [f"  key_{i}: value" for i in range(30)]


async def _collect(route: Route, *frames: str | bytes, **overrides: object) -> dict:
    """The tool's result for an app that sends ``frames`` and closes."""
    route.supervisor.running()
    route.target.frames = list(frames)
    return await manage(
        route.client, slug=SLUG, path="/ws", websocket=True, **overrides
    )


class TestTheRoute:
    async def test_outside_the_app_it_goes_through_cores_ingress(
        self, core_route: Route
    ) -> None:
        """With a session Supervisor minted, and without the user's token."""
        result = await _collect(core_route, "hello")

        assert result["messages"] == ["hello"]
        assert "hint" not in result
        [seen] = core_route.target.requests
        assert seen.path == "/ws"
        seen.assert_core_ingress_mount()
        assert (
            seen.headers["Cookie"]
            == f"ingress_session={core_route.supervisor.sessions[0]}"
        )
        assert "Authorization" not in seen.headers

    async def test_debug_logging_everywhere_keeps_the_session_out_of_the_log(
        self, core_route: Route, caplog: pytest.LogCaptureFixture
    ) -> None:
        """``LOG_LEVEL=DEBUG`` sets the root logger, which the vendored websockets
        client would follow, logging its handshake headers with the session."""
        caplog.set_level(logging.DEBUG)

        result = await _collect(core_route, "hello")

        assert result["messages"] == ["hello"]
        # Core runs in this process too; its own log is Home Assistant's to configure.
        ours = [r for r in caplog.records if not r.name.startswith("homeassistant")]
        session = core_route.supervisor.sessions[0]
        assert session not in "\n".join(record.getMessage() for record in ours)

    async def test_inside_the_app_the_component_carries_it_through_cores_ingress(
        self, bridge_route: Route
    ) -> None:
        result = await _collect(bridge_route, "\x1b[32mhello\x1b[0m", body=["ping"])

        assert result["messages"] == ["hello"]
        [seen] = bridge_route.target.requests
        assert seen.path == "/ws"
        seen.assert_core_ingress_mount()
        assert seen.headers["Cookie"] == (
            f"ingress_session={bridge_route.supervisor.sessions[0]}"
        )

    async def test_a_direct_port_reaches_an_app_without_ingress_or_a_session(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running(ingress=False)

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/compile",
            websocket=True,
            port=core_route.target.port,
        )

        assert result["closed_by"] == "server_closed"
        [seen] = core_route.target.requests
        assert seen.path == "/compile"
        assert "Cookie" not in seen.headers
        assert ("POST", "/ingress/session") not in core_route.supervisor.requests


class TestFrames:
    async def test_json_frames_are_parsed_and_text_kept(
        self, core_route: Route
    ) -> None:
        result = await _collect(
            core_route,
            '{"event": "line", "data": "Compiling..."}',
            "plain text",
            '{"event": "exit", "code": 0}',
        )

        assert result["messages"] == [
            {"event": "line", "data": "Compiling..."},
            "plain text",
            {"event": "exit", "code": 0},
        ]
        assert (result["message_count"], result["closed_by"]) == (3, "server_closed")
        assert "pagination" not in result

    async def test_terminal_escapes_are_stripped(self, core_route: Route) -> None:
        """Colours, a window title, cursor modes and charset switches, as a
        terminal's output carries them, also inside JSON (as ``\\u001b``)."""
        result = await _collect(
            core_route,
            "\x1b]0;root@host\x07\x1b]2;title\x1b\\\x1b[?25l\x1b(B\x1b=\x1b[32mSUCCESS\x1b[0m"
            " Build complete\x1b[?2004h\x1b>",
            json.dumps({"lines": ["\x1b[31mERROR\x1b[0m", 1]}),
        )

        assert result["messages"] == [
            "SUCCESS Build complete",
            {"lines": ["ERROR", 1]},
        ]

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_binary_frames_come_back_in_order_with_text_frames(
        self, routed_client: Route
    ) -> None:
        """A terminal such as ttyd answers only in binary frames."""
        result = await _collect(
            routed_client,
            "text message",
            "0\x1b[1mroot@host:~$ \x1b[0m ✓".encode(),
            b"\x00\xff",
            '{"event": "exit"}',
        )

        assert result["messages"] == [
            "text message",
            {"binary": "0root@host:~$  ✓"},
            {"binary_base64": base64.b64encode(b"\x00\xff").decode()},
            {"event": "exit"},
        ]


class TestBodyBase64:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_it_is_the_first_frame_and_binary(self, routed_client: Route) -> None:
        """An app whose client opens with a binary frame gets one."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        route.target.answer = _echo

        result = await manage(
            route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            body_base64=base64.b64encode(b"\xff\x00").decode(),
            message_limit=1,
            port=None if route.in_app else route.target.port,
        )

        assert route.target.received == [b"\xff\x00"]
        assert result["messages"] == [
            {"binary_base64": base64.b64encode(b"\xff\x00").decode()}
        ]


class TestSubprotocols:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_an_app_that_speaks_only_a_subprotocol_answers_once_offered_it(
        self, routed_client: Route
    ) -> None:
        route = routed_client
        route.target.subprotocols = ("tty",)

        result = await _collect(route, "hello", subprotocols=["tty"])

        assert (result["messages"], result["subprotocol"]) == (["hello"], "tty")
        [seen] = route.target.requests
        seen.assert_core_ingress_mount()
        assert seen.headers["Sec-WebSocket-Protocol"] == "tty"

    async def test_a_subprotocol_header_is_refused_in_request_headers(
        self, core_route: Route
    ) -> None:
        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                request_headers={"sec-websocket-protocol": "tty"},
            )
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == "request_headers"
        assert "subprotocols" in body["error"]["message"]
        assert core_route.supervisor.requests == []


class TestTheRequest:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_request_headers_reach_the_app(self, routed_client: Route) -> None:
        await _collect(routed_client, request_headers={"X-Api-Key": "k1"})

        [seen] = routed_client.target.requests
        assert seen.headers["X-Api-Key"] == "k1"

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_caller_cookie_arrives_beside_the_ingress_session(
        self, routed_client: Route
    ) -> None:
        await _collect(routed_client, request_headers={"Cookie": "app_session=s1"})

        [seen] = routed_client.target.requests
        assert seen.headers["Cookie"] == (
            f"app_session=s1; ingress_session={routed_client.supervisor.sessions[0]}"
        )


async def _replied(
    before_answers: list[set[asyncio.TimerHandle]], count: int
) -> set[asyncio.TimerHandle]:
    """The timers armed just before the app sent answer ``count`` (from 0)."""
    deadline = time.monotonic() + 10
    while len(before_answers) <= count:
        if time.monotonic() > deadline:
            raise AssertionError(f"the app sent {len(before_answers)} answers")
        await asyncio.sleep(0)
    return before_answers[count]


def _echo(frame: str | bytes) -> str | bytes:
    return frame if isinstance(frame, bytes) else f"got {frame}"


@asynccontextmanager
async def _raw_peer(farewell: bytes | None = None) -> AsyncIterator[int]:
    """The port of a WebSocket peer that answers the handshake and then, in the
    same write, sends ``farewell`` and hangs up; given none, it stays connected
    and reads nothing, so a large frame fills the socket's buffers and blocks
    its sender."""
    closing = asyncio.Event()

    async def answer(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        request = (await reader.readuntil(b"\r\n\r\n")).decode()
        key = re.findall(r"(?i)sec-websocket-key: (\S+)", request)[0]
        digest = hashlib.sha1(  # the handshake's own digest
            f"{key}258EAFA5-E914-47DA-95CA-C5AB0DC85B11".encode(),
            usedforsecurity=False,
        ).digest()
        writer.write(
            b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            b"Connection: Upgrade\r\nSec-WebSocket-Accept: "
            + base64.b64encode(digest)
            + b"\r\n\r\n"
            + (farewell or b"")
        )
        await writer.drain()
        if farewell is None:
            await closing.wait()
        writer.close()

    server = await asyncio.start_server(answer, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        closing.set()
        server.close()
        await server.wait_closed()


class TestSendMessages:
    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_each_goes_once_the_app_is_quiet_after_answering_the_last(
        self, hass: HomeAssistant, routed_client: Route
    ) -> None:
        """A queued answer must not reach a terminal before the prompt it
        answers was printed."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        route.target.answer = _echo
        before_answers: list[set[asyncio.TimerHandle]] = []
        route.target.replying = lambda: before_answers.append(timers(hass))
        call = asyncio.create_task(
            manage(
                route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                wait_for_close=False,
                body="first",
                send_messages=[
                    "second",
                    {"binary": "third ✓"},
                    {"binary_base64": base64.b64encode(b"\xff\x00").decode()},
                ],
                port=None if route.in_app else route.target.port,
            )
        )

        # Only a second of quiet after an answer sends the next item.
        for answer in range(3):
            await outwait(hass, 0.5, 1, await _replied(before_answers, answer))
        await outwait(hass, 1.5, 2, await _replied(before_answers, 3))

        result = await call
        assert route.target.received == [
            "first",
            "second",
            "third ✓".encode(),
            b"\xff\x00",
        ]
        assert result["messages"] == [
            "got first",
            "got second",
            {"binary": "third ✓"},
            {"binary_base64": base64.b64encode(b"\xff\x00").decode()},
        ]
        assert result["messages_sent"] == 3
        assert "warnings" not in result

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_items_left_unsent_when_collection_ends_are_reported(
        self, routed_client: Route
    ) -> None:
        """Without a body the first item goes at once."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        route.target.answer = _echo

        result = await manage(
            route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            message_limit=1,
            send_messages=["first", "second"],
            port=None if route.in_app else route.target.port,
        )

        assert route.target.received == ["first"]
        assert (result["messages"], result["messages_sent"]) == (["got first"], 1)
        [warning] = result["warnings"]
        assert "1 of 2" in warning
        assert "message_limit" in warning

    @pytest.mark.parametrize(
        "overrides",
        [{}, {"body": "x" * 60_000, "debug": True}],
        ids=["returned", "too-large"],
    )
    async def test_a_body_the_handshake_left_no_time_for_is_reported_unsent(
        self, core_route: Route, overrides: dict[str, object]
    ) -> None:
        """Otherwise an unsent command looks like one the app did not answer;
        a result too large to return must not say its frames went out.
        On a direct port: through Ingress, Core answers the handshake at once."""
        core_route.supervisor.running()
        core_route.target.stay_open = True
        core_route.target.ws_delay = 1.2

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            timeout=1,
            port=core_route.target.port,
            **({"body": "run"} | overrides),
        )

        assert core_route.target.received == []
        assert result["warnings"] == [
            "Collection ended (timeout) before the body was sent."
        ]

    @pytest.mark.parametrize(
        "frames",
        [
            {"body": "x" * (32 * 1024 * 1024)},
            {"body": "hello", "send_messages": ["x" * (32 * 1024 * 1024)]},
        ],
        ids=["body", "queued"],
    )
    async def test_an_app_that_stops_reading_cannot_hold_a_send_past_the_timeout(
        self, core_route: Route, frames: dict[str, object]
    ) -> None:
        """The frame outgrows the socket's buffers, so its send waits on a
        reader that never comes."""
        core_route.supervisor.running()

        async with _raw_peer() as port:
            result = await asyncio.wait_for(
                manage(
                    core_route.client,
                    slug=SLUG,
                    path="/ws",
                    websocket=True,
                    timeout=2,
                    port=port,
                    **frames,
                ),
                20,
            )

        assert result["closed_by"] == "timeout"
        assert len(result["warnings"]) == 1

    @pytest.mark.parametrize(
        "frames",
        [{"body": "run"}, {"send_messages": ["run"]}],
        ids=["body", "queued"],
    )
    async def test_an_app_that_hung_up_before_the_first_send_keeps_what_it_said(
        self, core_route: Route, frames: dict[str, object]
    ) -> None:
        """Its frame and its close arrive with the handshake, so the first
        send finds the connection closed."""
        core_route.supervisor.running()

        async with _raw_peer(b"\x81\x02hi\x88\x00") as port:
            result = await manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                port=port,
                **frames,
            )

        assert (result["messages"], result["closed_by"]) == (["hi"], "server_closed")
        assert len(result["warnings"]) == 1

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    @pytest.mark.parametrize("send", [["a"], None], ids=["sent", "nothing-sent"])
    async def test_a_transform_that_fails_says_whether_frames_went_out(
        self, routed_client: Route, send: list[str] | None
    ) -> None:
        """Fixing the expression and repeating the call would send them again."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        route.target.answer = _echo

        body = await rejected_call_body(
            manage(
                route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                send_messages=send,
                wait_for_close=False,
                python_transform="response = nope",
                port=None if route.in_app else route.target.port,
            )
        )

        assert route.target.received == (send or [])
        assert body.get("warnings") == (
            ["This call's frames were sent to the app; repeating it sends them again."]
            if send
            else None
        )

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_queued_message_is_not_sent_at_the_deadline(
        self, routed_client: Route
    ) -> None:
        """A command typed as the call ends would run with its output unread."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        route.target.answer = _echo

        result = await manage(
            route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            send_messages=["first", "second"],
            timeout=1,
            port=None if route.in_app else route.target.port,
        )

        assert route.target.received == ["first"]
        assert (result["messages_sent"], result["closed_by"]) == (1, "timeout")

    @pytest.mark.parametrize(
        "item",
        [
            {"text": "x"},
            {"binary_base64": "not base64!"},
            {"binary_base64": "é"},
            {"binary": "a", "binary_base64": "YQ=="},
        ],
        ids=["unknown-key", "bad-base64", "not-ascii", "two-keys"],
    )
    async def test_a_malformed_item_is_refused(
        self, core_route: Route, item: dict[str, str]
    ) -> None:
        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                send_messages=["fine", item],
            )
        )

        assert body["error"]["code"] == "VALIDATION_FAILED"
        assert body["parameter"] == "send_messages"
        assert ("not valid base64" in body["error"]["message"]) is (
            "binary_base64" in item and len(item) == 1
        )
        assert core_route.supervisor.requests == []


class TestWhyCollectionStopped:
    async def test_without_wait_for_close_it_returns_after_silence(
        self, hass: HomeAssistant, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.target.frames = ["first response"]
        core_route.target.hold = asyncio.Event()
        core_route.target.stay_open = True
        before = timers(hass)
        call = asyncio.create_task(
            manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                wait_for_close=False,
            )
        )

        # The frame comes once the call waits for it; the silence after it ends the call.
        await armed(hass, 1, 2.5, before)
        waiting = timers(hass)
        core_route.target.hold.set()
        await outwait(hass, 1, 2.5, waiting)

        result = await call
        assert (result["messages"], result["closed_by"]) == (
            ["first response"],
            "silence",
        )

    async def test_a_stream_that_never_closes_reports_a_timeout(
        self, hass: HomeAssistant, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.target.stay_open = True
        before = timers(hass)
        call = asyncio.create_task(
            manage(core_route.client, slug=SLUG, path="/ws", websocket=True)
        )

        await outwait(hass, 100, 121, before)

        assert (await call)["closed_by"] == "timeout"

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_timeout_bounds_a_stream_that_never_closes(
        self, hass: HomeAssistant, routed_client: Route
    ) -> None:
        """The reporter's client cancelled the default 120 seconds and got
        nothing back (#3291)."""
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True
        before = timers(hass)
        call = asyncio.create_task(
            manage(route.client, slug=SLUG, path="/ws", websocket=True, timeout=45)
        )

        await outwait(hass, 40, 45, before)

        assert (await call)["closed_by"] == "timeout"

    async def test_message_limit_stops_collection(self, bridge_route: Route) -> None:
        frames = [f"msg {i}" for i in range(10)]

        result = await _collect(bridge_route, *frames, message_limit=5)

        assert result["messages"] == frames[:5]
        assert result["closed_by"] == "message_limit"
        assert result["pagination"]["total_collected"] == 5

    async def test_the_safety_ceiling_is_told_apart_from_message_limit(
        self, bridge_route: Route
    ) -> None:
        frames = [f"msg {i}" for i in range(1001)]

        result = await _collect(bridge_route, *frames)

        assert result["closed_by"] == "safety_ceiling"
        assert result["message_count"] < len(frames)

    async def test_collection_stops_at_the_size_limit(
        self, bridge_route: Route
    ) -> None:
        frames = ["x" * 1024] * (TEXT_LIMIT // 1024 + 1)

        result = await _collect(bridge_route, *frames)

        assert result["closed_by"] == "size_limit"
        assert result["message_count"] < len(frames)

    async def test_a_result_too_large_to_return_is_replaced_by_a_hint(
        self, core_route: Route
    ) -> None:
        """Escaping doubles a frame of quotes once it is serialised."""
        result = await _collect(core_route, '"' * 30_000)

        assert result["error"] == "RESPONSE_TOO_LARGE"
        assert (result["truncated"], result["message_count"]) == (True, 1)
        assert "message_limit" in result["hint"]
        assert "messages" not in result

    @pytest.mark.parametrize("frames", [[], ['"' * 30_000]], ids=["empty", "too-large"])
    async def test_the_result_comes_with_the_apps_state(
        self, core_route: Route, frames: list[str | bytes]
    ) -> None:
        """Core closes the socket of a stopped app without an error."""
        core_route.supervisor.running(state=AddonState.STOPPED)
        core_route.target.frames = frames

        result = await manage(core_route.client, slug=SLUG, path="/ws", websocket=True)

        assert (result["closed_by"], result["state"]) == ("server_closed", "stopped")

    async def test_a_result_too_large_still_says_what_was_sent(
        self, core_route: Route
    ) -> None:
        """Without it an agent cannot tell its typed command went out, and
        types it again."""
        core_route.supervisor.running()
        core_route.target.stay_open = True
        core_route.target.answer = lambda _frame: '"' * 30_000

        result = await manage(
            core_route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            subprotocols=["tty"],
            send_messages=["first", "second"],
            message_limit=1,
            port=core_route.target.port,
        )

        assert result["error"] == "RESPONSE_TOO_LARGE"
        assert (result["messages_sent"], result["subprotocol"]) == (1, None)
        unsent, repeat = result["warnings"]
        assert "1 of 2" in unsent
        assert "sends them again" in repeat


class TestTheWindow:
    async def test_deep_json_can_be_skipped(self, core_route: Route) -> None:
        deep = "[" * 1100 + '"first"' + "]" * 1100
        result = await _collect(core_route, deep, "next", message_offset=1)
        assert result["messages"] == ["next"]

    @pytest.mark.parametrize(
        ("offset", "limit", "returned"),
        [
            (2, None, ["m2", "m3", "m4"]),
            (1, 2, ["m1", "m2"]),
            (10, None, []),
            (-5, None, ["m0", "m1", "m2", "m3", "m4"]),
            (0, -1, []),
        ],
        ids=[
            "offset",
            "offset-and-limit",
            "past-the-end",
            "negative-offset",
            "negative-limit",
        ],
    )
    async def test_offset_and_limit_select_the_returned_messages(
        self, bridge_route: Route, offset: int, limit: int | None, returned: list[str]
    ) -> None:
        frames = [f"m{i}" for i in range(5)]

        result = await _collect(
            bridge_route, *frames, message_offset=offset, message_limit=limit
        )

        assert result["messages"] == returned
        if offset > 0 or limit is not None:
            assert result["pagination"]["offset"] == max(offset, 0)
            assert result["pagination"]["returned"] == len(returned)
        else:
            assert "pagination" not in result


class TestSummarize:
    async def test_a_long_run_of_config_lines_is_elided_with_context(
        self, core_route: Route
    ) -> None:
        frames = [
            "INFO Reading configuration...",
            *YAML,
            "INFO Configuration is valid!",
        ]

        result = await _collect(core_route, *frames, summarize=True)

        messages = result["messages"]
        assert messages[:3] == frames[:3]
        assert messages[3]["elided"] == len(YAML) - 4
        assert "summarize=False" in messages[3]["note"]
        assert messages[4:] == frames[-3:]
        assert result["summary"]["elided_count"] == len(YAML) - 4

    async def test_a_short_run_of_config_lines_is_kept(self, core_route: Route) -> None:
        result = await _collect(core_route, *YAML[:9], summarize=True)

        assert result["messages"] == YAML[:9]
        assert "summary" not in result

    async def test_a_log_line_splits_a_run(self, core_route: Route) -> None:
        frames = [*YAML[:5], "INFO something happened", *YAML[5:10]]

        result = await _collect(core_route, *frames, summarize=True)

        assert result["messages"] == frames

    async def test_an_esphome_validate_stream_keeps_its_signals(
        self, core_route: Route
    ) -> None:
        dump = [f"    key_{i}: val_{i}" for i in range(100)]
        exit_event = {"event": "exit", "code": 0}
        frames = [
            "INFO Reading configuration motion1.yaml...",
            *dump,
            "INFO Configuration is valid!",
            json.dumps(exit_event),
        ]

        result = await _collect(core_route, *frames, summarize=True)

        messages = result["messages"]
        assert messages[0] == frames[0]
        assert messages[3]["elided"] == len(dump) - 4
        assert messages[-2:] == ["INFO Configuration is valid!", exit_event]

    async def test_the_stream_comes_back_whole_by_default(
        self, core_route: Route
    ) -> None:
        """The elision heuristic is shaped around one app's output; a generic
        call keeps every message."""
        core_route.supervisor.running()
        core_route.target.frames = list(YAML)

        result = await call_tool(
            core_route.client, slug=SLUG, path="/ws", websocket=True
        )

        assert result["messages"] == YAML
        assert "summary" not in result

    async def test_a_transform_filters_mixed_messages(self, core_route: Route) -> None:
        frames = [
            '{"level": "INFO", "msg": "start"}',
            "raw text",
            '{"level": "ERROR", "msg": "boom"}',
            "another line",
        ]

        result = await _collect(
            core_route,
            *frames,
            python_transform="response = [m for m in response if 'ERROR' in str(m) or 'raw' in str(m)]",
        )

        assert result["messages"] == ["raw text", {"level": "ERROR", "msg": "boom"}]
        assert (result["transformed"], result["pre_transform_message_count"]) == (
            True,
            4,
        )
        assert result["message_count"] == 2


class TestFailedConnections:
    async def test_an_app_that_never_completes_the_handshake_times_out(
        self, hass: HomeAssistant, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.target.hang = True
        before = timers(hass)
        call = asyncio.create_task(
            manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                port=core_route.target.port,
            )
        )
        await core_route.target.arrived.wait()

        await outwait(hass, 5, 11, before)

        body = await rejected_call_body(call)
        assert body["error"]["code"] == "TIMEOUT_OPERATION"
        assert "check its status before retrying" in body["error"]["suggestion"]

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_structured_body_is_sent_as_json(
        self, routed_client: Route
    ) -> None:
        """An app's JSON command channel gets JSON, not Python's repr."""
        body = ["ping", {"n": 1, "line": "\x1b[31mERROR\x1b[0m"}]
        route = routed_client
        route.supervisor.running()
        route.target.stay_open = True

        result = await manage(
            route.client,
            slug=SLUG,
            path="/ws",
            websocket=True,
            body=body,
            debug=True,
            wait_for_close=False,
            port=None if route.in_app else route.target.port,
        )
        assert [json.loads(frame) for frame in route.target.received] == [body]
        assert result["_debug"]["initial_message"] == body

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_an_app_that_closes_at_once_ends_the_same_on_both_routes(
        self, routed_client: Route
    ) -> None:
        """Straight to its port, or through Core's ingress view, which hands
        the closed socket on; nothing is lost."""
        route = routed_client
        result = await _collect(
            route,
            body={"type": "spawn"},
            port=None if route.in_app else route.target.port,
        )

        assert (result["messages"], result["closed_by"]) == ([], "server_closed")
        assert ("hint" in result) is route.in_app
        # Through ingress this is Core's own close; Core drops the app's.
        assert result["close_code"] == 1000

    async def test_an_app_that_closes_with_a_reason_has_it_returned(
        self, core_route: Route
    ) -> None:
        """An app may refuse a login only this way; without the reason the call
        reads as a plain success with no messages."""
        core_route.target.close_with = (4001, b"Invalid or expired token")

        result = await _collect(core_route, port=core_route.target.port)

        assert (result["closed_by"], result["close_code"]) == ("server_closed", 4001)
        assert result["close_reason"] == "Invalid or expired token"

    @pytest.mark.parametrize(
        "routed_client", ["core_route", "bridge_route"], indirect=True
    )
    async def test_a_handshake_refused_behind_ingress_is_not_a_silent_success(
        self, routed_client: Route
    ) -> None:
        """Core's ingress accepts the connection before it reaches the app, so
        the refusal only shows as a close with nothing received."""
        routed_client.target.ws_status = 401

        result = await _collect(routed_client)

        assert (result["messages"], result["closed_by"]) == ([], "server_closed")
        assert "may have refused" in result["hint"]
        assert "slug='supervisor'" in result["hint"]

    @pytest.mark.parametrize(
        ("status", "front_door", "offered"), [(401, "absent", True), (403, True, False)]
    )
    async def test_a_refused_direct_port_handshake_offers_the_front_door_only_when_shut(
        self, core_route: Route, status: int, front_door: object, offered: bool
    ) -> None:
        schema = [{"name": "leave_front_door_open", "type": "bool"}]
        options = (
            {} if front_door == "absent" else {"leave_front_door_open": front_door}
        )
        core_route.supervisor.running(options=options, schema=schema)
        core_route.target.ws_status = status

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/ws",
                websocket=True,
                port=core_route.target.port,
            )
        )

        primary = body["error"]["suggestion"]
        assert ("options={'leave_front_door_open': True}" in primary) is offered
        assert ("app's own authentication" in primary) is not offered

    async def test_a_missing_websocket_path_keeps_the_path_hint(
        self, core_route: Route
    ) -> None:
        core_route.supervisor.running()
        core_route.target.ws_status = 404

        body = await rejected_call_body(
            manage(
                core_route.client,
                slug=SLUG,
                path="/nowhere",
                websocket=True,
                port=core_route.target.port,
            )
        )

        assert "handshake failed" in body["error"]["message"]
        assert any(
            "supports WebSocket on this path" in s for s in body["error"]["suggestions"]
        )
