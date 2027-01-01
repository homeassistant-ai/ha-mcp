"""The client's own connection: what it logs of its frames, and a
connect or close that is cancelled before it is done."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.websockets.protocol import State
from ha_mcp.client.exceptions import HomeAssistantCommandError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient

from ._websocket_client_core import WS_LOGGER, held_auth
from ._ws_transport import answers_unread, connected_ws, until

APPROVAL = "ha_mcp_approval_response"


async def test_the_debug_log_names_frames_and_holds_nothing_they_carry(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The debug log is what users attach to issues. The approval PIN (#2502)
    still has to reach its handler, and a camera's state carries its token. A
    command's own field can share its name with one the log shows."""
    hass.states.async_set("camera.door", "idle", {"access_token": "c0ffee"})
    caplog.set_level(logging.DEBUG, logger=WS_LOGGER)
    seen: list[dict[str, Any]] = []

    async def handler(event: dict[str, Any]) -> None:
        seen.append(event)

    async with connected_ws(core_client) as client:
        client.add_event_handler(APPROVAL, handler)
        await client.subscribe_events(APPROVAL)
        await client.send_command(
            "fire_event", event_type=APPROVAL, event_data={"pin": "2468"}
        )
        await until(lambda: bool(seen))
        reply = await client.send_command("get_states")
        with pytest.raises(HomeAssistantCommandError, match="2468"):
            await client.send_command(
                "get_states",
                success="2468",
                domain="2468",
                service="2468",
                error={"code": "2468"},
            )
        with pytest.raises(HomeAssistantCommandError, match="not found"):
            await client.send_command(
                "call_service",
                domain="lock",
                service="open",
                service_data={"code": "2468"},
                target={"entity_id": "camera.door"},
            )

    assert seen[0]["data"] == {"pin": "2468"}
    assert reply["result"][0]["attributes"]["access_token"] == "c0ffee"
    logged = "\n".join(r.getMessage() for r in caplog.records if r.name == WS_LOGGER)
    for line in (
        r"sending: {'id': \d+, 'type': 'fire_event'}",
        r"received: {'id': \d+, 'type': 'event'}",
        r"received: {'id': \d+, 'type': 'result'}",
        r"received: .*'error_code': 'invalid_format'",
        r"sending: .*'type': 'call_service', 'domain': 'lock', 'service': 'open'}",
    ):
        assert re.search(line, logged)
    for carried in ("2468", "c0ffee", "camera.door", APPROVAL):
        assert carried not in logged


async def test_the_servers_own_token_stays_out_of_every_debug_log(
    core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Debug logging for everything reaches the WebSocket library too, whose
    lines print the handshake's headers and the login as sent."""
    caplog.set_level(logging.DEBUG)

    async with connected_ws(core_client) as client:
        await client.send_command("ping")

    assert re.search(r"sending: {'id': \d+, 'type': 'ping'}", caplog.text)
    # The library cuts a frame it prints, so a piece of the token counts.
    assert core_client.token[:30] not in caplog.text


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


@pytest.mark.parametrize("closing", [False, True], ids=["reader", "handshake"])
async def test_a_cancelled_close_drops_the_connection_and_stays_cancelled(
    core_client: HomeAssistantClient, closing: bool
) -> None:
    """A caller's deadline that ran out while the client stopped its reader was
    lost, so the caller went on waiting; one that ran out during the closing
    handshake left the socket open."""
    async with connected_ws(core_client) as client:
        websocket = client.websocket
        assert websocket is not None
        with answers_unread(client):
            close = asyncio.ensure_future(client.disconnect())
            await asyncio.sleep(0)
            if closing:
                await until(lambda: websocket.state is State.CLOSING)
            close.cancel()
            with pytest.raises(asyncio.CancelledError):
                await close

            assert websocket.state is State.CLOSED
            assert client.is_connected is False
