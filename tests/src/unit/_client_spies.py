"""Call-through spies on the server's client: the test sees what was sent, Core still answers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from copy import copy
from unittest.mock import AsyncMock, patch

from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient


@contextmanager
def sent_messages(client: HomeAssistantClient) -> Iterator[AsyncMock]:
    """Spy on every WebSocket command the client sends (``collect_ws_command``
    sends through ``run_ws_command``)."""
    with patch.object(client, "run_ws_command", wraps=client.run_ws_command) as spy:
        yield spy


@contextmanager
def down_after_states(
    client: HomeAssistantClient, error: str = "connection dropped"
) -> Iterator[AsyncMock]:
    """Core answers ``get_states``; every other WebSocket command gets no
    answer, as when the connection drops after the states."""
    reader = copy(client)
    with (
        patch.object(client, "get_states", wraps=reader.get_states),
        patch.object(
            client, "run_ws_command", side_effect=HomeAssistantConnectionError(error)
        ) as spy,
    ):
        yield spy


@contextmanager
def sent_commands(socket: HomeAssistantWebSocketClient) -> Iterator[AsyncMock]:
    """Spy on the socket's commands; Core still answers each one."""
    with patch.object(socket, "send_command", wraps=socket.send_command) as spy:
        yield spy


@contextmanager
def routing_spies(
    client: HomeAssistantClient, socket: HomeAssistantWebSocketClient
) -> Iterator[tuple[AsyncMock, AsyncMock]]:
    """Spies on the legacy bridge and the pooled component socket."""
    with (
        patch.object(client, "run_ws_command", wraps=client.run_ws_command) as legacy,
        patch.object(socket, "send_command", wraps=socket.send_command) as component,
    ):
        yield legacy, component
