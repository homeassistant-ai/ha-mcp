"""The component bridge that calls Core's ``homeassistant__call_action``.

Moved out of ``tools_service.py`` (already over the module-size ratchet line)
into this mixin so that module shrinks rather than grows. ``ServiceTools``
composes it alongside its other responsibilities.
"""

from __future__ import annotations

import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
)
from ..client.websocket_client import get_websocket_client
from .component_advice import raise_component_unusable
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
    raise_malformed_reply,
)
from .helpers import raise_core_refusal
from .service_response import SERVICE_FAILED_AFTER_DISPATCH_HINT

# The component command that calls Core's ``homeassistant__call_action`` tool
# and returns its answer with the context id of the dispatched event.
WS_CALL_ACTION = "ha_mcp_tools/call_action"

logger = logging.getLogger(__name__)


class _AmbiguousDispatch:
    """Sentinel type for a post-send-ambiguous component write (see below)."""


# Returned by ``_call_action_via_component`` when the component frame was SENT but
# its response/confirmation never arrived (a response-wait timeout or a post-send
# transport drop): the write MAY have landed, so the caller reports it as ``partial``
# and MUST NOT re-POST via the legacy path (D9 at-most-once — an ambiguous post-send
# outcome is never retried). Distinct from ``None`` (the component provably never
# dispatched → a safe legacy first fire).
_COMPONENT_DISPATCH_AMBIGUOUS = _AmbiguousDispatch()


class ActionCallMixin:
    """The component ``ha_mcp_tools/call_action`` bridge."""

    _client: HomeAssistantClient

    async def _send_action_command(self, params: dict[str, Any]) -> tuple[str, Any]:
        """Send one call_action frame, classifying failures by send boundary."""
        try:
            ws = await get_websocket_client(
                url=self._client.base_url,
                token=self._client.token,
                verify_ssl=getattr(self._client, "verify_ssl", None),
            )
        except Exception as exc:  # noqa: BLE001
            return "not_sent", exc
        try:
            return "raw", await ws.send_command(WS_CALL_ACTION, **params)
        except HomeAssistantCommandNotSent as exc:
            return "not_sent", exc
        except HomeAssistantCommandError as exc:
            return (
                ("unknown_command", exc)
                if is_unknown_command(exc)
                else ("refused", exc)
            )
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "%s post-send timeout/drop; outcome unknown (not retried): %r",
                WS_CALL_ACTION,
                exc,
            )
            return "ambiguous", None

    def _handle_action_send_failure(
        self,
        status: str,
        payload: Any,
        *,
        caps: Any,
        legacy_allowed: bool,
        without: str,
    ) -> None:
        """Map a failed/refused call_action frame, or return None to fall back."""
        if status == "unknown_command":
            invalidate_caps(self._client)
        if status == "refused":
            # The frame reached Core and was refused: never retry it on REST.
            reply = (
                {"error": str(payload), **payload.refusal_fields()}
                if isinstance(payload, HomeAssistantCommandError)
                else {"error": str(payload)}
            )
            raise_core_refusal(
                WS_CALL_ACTION,
                reply,
                {"component_path": WS_CALL_ACTION},
                suggestions=[SERVICE_FAILED_AFTER_DISPATCH_HINT],
            )
        component_failed(WS_CALL_ACTION, f"not sent: {payload!r}", payload)
        if legacy_allowed:
            return
        raise_component_unusable(caps, without)

    async def _call_action_via_component(
        self,
        *,
        action: str,
        target: dict[str, Any] | None,
        data: dict[str, Any] | None,
        legacy_allowed: bool,
        without: str,
    ) -> dict[str, Any] | _AmbiguousDispatch | None:
        """Call Core's ``homeassistant__call_action`` through the component.

        Returns the component's ``{ok, answer, context_id}``; ``None`` only when
        ``legacy_allowed`` and the frame was provably not sent or refused as an
        unknown command (the frozen plain-call route). A post-send timeout or
        drop returns the ambiguous sentinel and is never retried.
        """
        caps = await get_component_caps(self._client)
        if not component_supports(caps):
            if legacy_allowed:
                return None
            raise_component_unusable(caps, without)
        params: dict[str, Any] = {"action": action}
        if target is not None:
            params["target"] = target
        if data:
            params["data"] = data
        status, payload = await self._send_action_command(params)
        if status == "ambiguous":
            return _COMPONENT_DISPATCH_AMBIGUOUS
        if status != "raw":
            self._handle_action_send_failure(
                status,
                payload,
                caps=caps,
                legacy_allowed=legacy_allowed,
                without=without,
            )
            return None
        result = payload.get("result") if isinstance(payload, dict) else None
        if not isinstance(result, dict) or not isinstance(result.get("ok"), bool):
            raise_malformed_reply(WS_CALL_ACTION, "answered without a usable result")
        answer = result.get("answer")
        changed = result.get("changed_states")
        return {
            "ok": result["ok"],
            "answer": answer if isinstance(answer, dict) else {"error": str(answer)},
            "context_id": result.get("context_id"),
            "changed_states": changed if isinstance(changed, list) else [],
        }
