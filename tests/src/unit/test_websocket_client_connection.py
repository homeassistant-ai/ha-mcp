"""The client's own connection: what it logs of its frames, and a
connect that is cancelled before Core has let it in."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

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

    # A single mapping argument is the record's ``args`` itself.
    logged = [
        record.args
        for record in caplog.records
        if record.name == WS_LOGGER
        and record.msg.startswith("WebSocket received:")
        and isinstance(record.args, dict)
        and record.args.get("event", {}).get("event_type") == APPROVAL
    ]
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


async def test_an_entitys_access_token_does_not_reach_the_debug_log(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Core puts a camera's token into its state and a camera's or media
    player's into the picture's URL; the debug log is what users attach to
    issues."""
    hass.states.async_set(
        "camera.door",
        "idle",
        {
            "access_token": "c0ffee",
            "entity_picture": "/api/camera_proxy/camera.door?token=c0ffee",
        },
    )
    hass.states.async_set(
        "media_player.tv",
        "playing",
        {"entity_picture_local": "/api/media_player_proxy/tv?token=c0ffee"},
    )
    caplog.set_level(logging.DEBUG, logger=WS_LOGGER)

    async with connected_ws(core_client) as client:
        reply = await client.send_command("get_states")

    assert reply["result"][0]["attributes"]["access_token"] == "c0ffee"
    logged = [r.getMessage() for r in caplog.records if r.name == WS_LOGGER]
    assert any("camera.door" in line and "media_player.tv" in line for line in logged)
    assert not [line for line in logged if "c0ffee" in line]


async def test_a_reply_with_every_state_is_one_bounded_debug_line(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Written whole and twice, a few tool calls filled the log that debug
    logging was switched on to read."""
    for number in range(200):
        hass.states.async_set(f"sensor.number_{number}", "1")
    caplog.set_level(logging.DEBUG, logger=WS_LOGGER)

    async with connected_ws(core_client) as client:
        reply = await client.send_command("get_states")

    assert len(reply["result"]) == 200
    (line,) = [
        message
        for r in caplog.records
        if r.name == WS_LOGGER and "sensor.number_0" in (message := r.getMessage())
    ]
    assert len(line) < 2_100


async def test_the_servers_own_token_stays_out_of_every_debug_log(
    core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Debug logging for everything reaches the WebSocket library too, whose
    lines print the handshake's headers and the login as sent."""
    caplog.set_level(logging.DEBUG)

    async with connected_ws(core_client) as client:
        await client.send_command("ping")

    assert "'type': 'ping'" in caplog.text
    # The library cuts a frame it prints, so a piece of the token counts.
    assert core_client.token[:30] not in caplog.text


async def test_a_sent_frame_is_masked_and_cut_like_a_received_one(
    core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger=WS_LOGGER)

    async with connected_ws(core_client) as client:
        await client.send_command(
            "fire_event",
            event_type="probe",
            event_data={"pin": "2468", "text": "x" * 5_000},
        )

    (line,) = [
        message
        for r in caplog.records
        if r.name == WS_LOGGER and "fire_event" in (message := r.getMessage())
    ]
    assert "2468" not in line
    assert len(line) < 2_100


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
