"""Sending a command that subscribes on its own id, and collecting its events.

``HomeAssistantWebSocketClient`` inherits the mixin, which uses the client's
own send, pending-answer and release paths.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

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


class CommandCollectingMixin:
    """``send_command_collecting``; the client defines what is declared here."""

    _state: WebSocketConnectionState

    def get_next_message_id(self) -> int:
        raise NotImplementedError

    def register_pending_response(
        self, message_id: int
    ) -> asyncio.Future[dict[str, Any]]:
        raise NotImplementedError

    def cancel_pending_response(self, message_id: int) -> None:
        raise NotImplementedError

    async def send_json_message(self, message: dict[str, Any]) -> None:
        raise NotImplementedError

    async def release_subscription(self, subscription_id: int) -> None:
        raise NotImplementedError

    async def _run_cleanup(self, coro: Coroutine[Any, Any, object], what: str) -> bool:
        raise NotImplementedError

    async def _release_abandoned_subscription(self, message_id: int) -> bool | None:
        raise NotImplementedError

    async def send_command_collecting(
        self, command_type: str, *, listen: float, **kwargs: Any
    ) -> dict[str, Any]:
        """Send a command, collect the events Core sends on its id, then release it.

        Some integration commands open a subscription on their own id: they send
        progress or results as events, before their answer (``zwave_js/backup_nvm``)
        or after it (``zwave_js/add_node``). The queue is registered before the
        send, so every event before the answer is kept; ``listen`` is how many
        seconds to keep collecting after the answer. Then the id is released,
        whatever happened, so no subscription outlives the call.

        ``_wait_timeout`` in ``kwargs`` is the wait for the answer, as for
        :meth:`send_command`. A failed answer raises as there.

        Returns ``send_command``'s result plus ``events`` (each event's payload,
        oldest first, the newest kept when there are more than
        ``MAX_COLLECTED_EVENTS``), ``events_dropped`` and ``held_subscription``:
        Core's answer to the release, True when the command held a subscription,
        False when it held none, None when the release got no answer.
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
            self._state.unregister_subscription_queue(message_id)
            self.cancel_pending_response(message_id)
            self._state.mark_abandoned_subscription(message_id, command_type)
            await self._run_cleanup(
                self._release_abandoned_subscription(message_id),
                f"release {command_type}({message_id})",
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
                except TimeoutError, asyncio.QueueEmpty:
                    break
                events.append(event.get("event"))
                received += 1
        except BaseException:
            await self.release_subscription(message_id)
            raise
        self._state.unregister_subscription_queue(message_id)
        try:
            held = await self._release_abandoned_subscription(message_id)
        except Exception:  # noqa: BLE001  # the release got no answer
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
