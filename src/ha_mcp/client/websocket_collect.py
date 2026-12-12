"""Sending a command that subscribes on its own id, and collecting its events.

``HomeAssistantWebSocketClient`` inherits the mixin, which uses the client's
own send, pending-answer and release paths.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import TYPE_CHECKING, Any, Protocol

from .exceptions import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
)

if TYPE_CHECKING:
    from .websocket_state import WebSocketConnectionState

logger = logging.getLogger(__name__)

# How many events ``send_command_collecting`` returns: a statistics stream sends
# one per change, and every one goes into the caller's reply.
MAX_COLLECTED_EVENTS = 50


def command_reply(response: dict[str, Any]) -> dict[str, Any]:
    """Turn Home Assistant's reply to a command into the client's result."""
    if response.get("type") == "result":
        if response.get("success") is False:
            raise HomeAssistantCommandError.from_ws_error(
                response.get("error", {}), "Command failed"
            )
        return {
            "success": response.get("success", True),
            "result": response.get("result"),
        }
    if response.get("type") == "pong":
        return {"success": True, "type": "pong"}
    logger.warning(f"Unexpected WebSocket response type: {response.get('type')}")
    return {"success": True, **response}


class _CollectingClient(Protocol):
    """What ``send_command_collecting`` uses of the client that inherits it."""

    _state: WebSocketConnectionState

    def get_next_message_id(self) -> int:
        """Return the id for the next command."""

    def register_pending_response(
        self, message_id: int
    ) -> asyncio.Future[dict[str, Any]]:
        """Return the future that resolves with the command's answer."""

    async def send_json_message(self, message: dict[str, Any]) -> None:
        """Send a message over the WebSocket connection."""

    async def release_subscription(self, subscription_id: int) -> None:
        """Release a subscription by its command's id."""

    async def _abandon(self, message_id: int, command_type: str, what: str) -> None:
        """Give up on a sent command whose answer nobody will await."""

    async def _release_abandoned_subscription(self, message_id: int) -> bool | None:
        """Ask Home Assistant to drop a subscription no caller holds."""


class CommandCollectingMixin:
    """``send_command_collecting``, for a class that is a ``_CollectingClient``."""

    async def send_command_collecting(
        self: _CollectingClient, command_type: str, *, listen: float, **kwargs: Any
    ) -> dict[str, Any]:
        """Send a command, collect the events Core sends on its id, then release it.

        Some integration commands open a subscription on their own id: they send
        progress or results as events, before their answer (``zwave_js/backup_nvm``)
        or after it (``zwave_js/add_node``). The queue is registered before the
        send, so every event before the answer is received; ``listen`` is how many
        seconds to keep collecting after the answer. Then the id is released,
        whatever happened, so no subscription outlives the call.

        ``_wait_timeout`` in ``kwargs`` is the wait for the answer, as for
        :meth:`send_command`. A failed answer raises as there.

        Returns ``send_command``'s result plus ``events`` (each event's payload,
        oldest first, the newest kept when there are more than
        ``MAX_COLLECTED_EVENTS``), ``events_dropped`` and ``held_subscription``:
        Core's answer to the release, True when the command held a subscription,
        False when it held none, None when the release could not be confirmed
        (no answer, a refusal or a lost connection). A connection that drops
        during ``listen`` ends the collecting; the events so far come back.
        """
        if not self._state.is_ready:
            raise HomeAssistantCommandNotSent("WebSocket not authenticated")
        from . import websocket_client  # read at call time; tests shorten it

        wait_timeout: float = kwargs.pop(
            "_wait_timeout", websocket_client.DEFAULT_COMMAND_WAIT_TIMEOUT
        )
        message_id = self.get_next_message_id()
        message = {"id": message_id, "type": command_type, **kwargs}
        queue = self._state.register_subscription_queue(message_id)
        future = self.register_pending_response(message_id)
        try:
            # Same error semantics as send_command: a failed send is ambiguous.
            await self.send_json_message(message)
            try:
                response = await asyncio.wait_for(future, timeout=wait_timeout)
            except TimeoutError as e:
                raise HomeAssistantCommandTimeout("Command timeout") from e
        except BaseException:
            # Unanswered: Core may hold the subscription now or once it answers.
            await self._abandon(
                message_id, command_type, f"release {command_type}({message_id})"
            )
            raise
        events: deque[Any] = deque(maxlen=MAX_COLLECTED_EVENTS)
        received = 0
        try:
            reply = command_reply(response)
            deadline = asyncio.get_running_loop().time() + listen
            while True:
                remaining = deadline - asyncio.get_running_loop().time()
                try:
                    if remaining > 0:
                        event = await asyncio.wait_for(queue.get(), remaining)
                    else:
                        event = queue.get_nowait()
                except TimeoutError, asyncio.QueueEmpty, asyncio.QueueShutDown:
                    break  # window over, or the connection dropped
                events.append(event.get("event"))
                received += 1
        except BaseException:
            await self.release_subscription(message_id)
            raise
        self._state.unregister_subscription_queue(message_id)
        try:
            held = await self._release_abandoned_subscription(message_id)
        except Exception as e:  # noqa: BLE001  # the reply carries held=None
            logger.warning(
                "release %s(%s) got no answer, retrying once: %s",
                command_type,
                message_id,
                e,
            )
            await self.release_subscription(message_id)
            held = None
        except BaseException:
            await self.release_subscription(message_id)
            raise
        return {
            **reply,
            "events": list(events),
            "events_dropped": received - len(events),
            "held_subscription": held,
        }
