"""The client's own connection: what it logs of received frames, and a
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

from ._websocket_client_core import held_auth
from ._ws_transport import connected_ws, until

APPROVAL = "ha_mcp_approval_response"


async def test_what_a_frame_holds_reaches_the_handler_but_not_the_debug_log(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """With debug logging on to diagnose something else, the user's approval PIN
    (#2502) or words would land in Home Assistant's log in clear text. The root
    logger is the one ``LOG_LEVEL=DEBUG`` sets: the vendored websockets client
    would follow it and log the token and a preview of every raw frame."""
    caplog.set_level(logging.DEBUG)
    data = {"pin": "2468", "nested": {"intent_input": "unlock the side door"}}
    seen: list[dict[str, Any]] = []

    async def handler(event: dict[str, Any]) -> None:
        seen.append(event)

    async with connected_ws(core_client) as client:
        client.add_event_handler(APPROVAL, handler)
        subscription = await client.subscribe_events(APPROVAL)
        hass.bus.async_fire(APPROVAL, data)
        await until(lambda: bool(seen))

    assert seen[0]["data"] == data
    # Core runs in this process too; its own log is Home Assistant's to configure.
    ours = [r for r in caplog.records if not r.name.startswith("homeassistant")]
    text = "\n".join(record.getMessage() for record in ours)
    assert f"'id': {subscription}, 'type': 'event'" in text
    for secret in (core_client.token, "2468", "side door"):
        assert secret not in text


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
