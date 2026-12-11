"""Sending a WebSocket command to Home Assistant.

``send_ws_command`` returns Core's ``result`` and lets Core's refusal
(``HomeAssistantCommandError``) propagate with its code, so a caller either
lets it reach the user or catches it on purpose. ``send_enveloped`` is the
older ``{"success": False, ...}`` reply that ``send_websocket_message`` keeps
for callers that have not moved yet.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, NoReturn

from .exceptions import (
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
    websocket_close_error_type,
)
from .websocket_log import frame_for_log

if TYPE_CHECKING:
    from .rest_client import HomeAssistantClient

logger = logging.getLogger(__name__)


def _no_answer_errors() -> tuple[type[BaseException], ...]:
    from .rest_client import _NO_ANSWER_ERRORS

    return _NO_ANSWER_ERRORS


async def _acquire(client: HomeAssistantClient, message: dict[str, Any]) -> Any:
    """The pooled socket for this client's credentials."""
    from .websocket_client import get_websocket_client

    try:
        # Keyed to this client's credentials (base_url + token), so OAuth mode
        # uses the token's real HA credentials, not the global sentinel
        # settings; verify_ssl is in the key so a verify_ssl=False client never
        # shares a default-verification one.
        return await get_websocket_client(
            url=client.base_url, token=client.token, verify_ssl=client.verify_ssl
        )
    except Exception as e:
        # No usable connection, whatever was raised (an auth failure, the
        # pool-lock guard's bare ``Exception``): nothing was sent.
        logger.error(f"WebSocket transport failed ({message.get('type')}): {e}")
        raise HomeAssistantCommandNotSent(str(e)) from e


async def _send(ws_client: Any, message: dict[str, Any], listen: float | None) -> Any:
    fields = message.copy()
    command: str = fields.pop("type")
    if listen is None:
        return await ws_client.send_command(command, **fields)
    return await ws_client.send_command_collecting(command, listen, **fields)


def _no_answer(message: dict[str, Any], error: BaseException) -> NoReturn:
    """One error channel for "no answer came back" (#1947): the caller decides
    the policy. A raw close during send can carry the same size error as a close
    observed by the socket reader."""
    logger.error(f"WebSocket transport failed ({message.get('type')}): {error}")
    if isinstance(error, HomeAssistantConnectionError):
        # Re-raised unchanged so subtypes and the traceback survive.
        raise error
    raise websocket_close_error_type(error)(str(error)) from error


def _log_refusal(
    message: dict[str, Any], error: Exception, expected_error_codes: frozenset[str]
) -> None:
    # Name the command in the log line: a bare "Command failed: Unknown
    # command." is undiagnosable from a user's log (issue #1889 took a live
    # reproduction to attribute).
    code = getattr(error, "code", None)
    logger.log(
        logging.DEBUG if code in expected_error_codes else logging.ERROR,
        f"WebSocket message failed {frame_for_log(message)}: {code or error}",
    )


def _template_verdict(
    message: dict[str, Any],
    reply: dict[str, Any],
    expected_error_codes: frozenset[str],
) -> dict[str, Any]:
    """The render's result, or its failure raised: a render error as a refusal,
    the wait that ran out as the command timeout.

    Raised here, outside the send's handler for lost connections: a render that
    sent no verdict left the socket healthy, so it is not a lost connection.
    """
    if reply.get("success") is not False:
        return reply
    error = str(reply.get("error", "Unknown error"))
    if reply.get("no_verdict"):
        raise HomeAssistantCommandTimeout(error)
    refusal = HomeAssistantCommandError.from_reply(
        {**reply, "error_code": reply.get("error_code") or "template_error"}, error
    )
    _log_refusal(message, refusal, expected_error_codes)
    raise refusal


async def send_ws_command(
    client: HomeAssistantClient,
    message: dict[str, Any],
    *,
    expected_error_codes: frozenset[str] = frozenset(),
) -> Any:
    """Send ``message`` and return the ``result`` Core answers with.

    Core's refusal raises ``HomeAssistantCommandError`` with its code, a failure
    to send or to get an answer raises the transport error, and a local bug
    raises as itself. A refusal whose code is in ``expected_error_codes`` is an
    answer the caller handles, so it is logged at debug, not error.
    ``render_template`` returns its whole verdict (``result``, ``listeners`` and
    any ``warnings``), and a render error raises as a refusal coded
    ``template_error``.
    """
    ws_client = await _acquire(client, message)
    # A command is sent once: once it went out, Home Assistant may have run it,
    # so no failure below is retried.
    is_render = message.get("type") == "render_template"
    try:
        if is_render:
            # A subscription; see ``_handle_render_template``. A fault on this
            # side propagates as itself.
            verdict = await client._handle_render_template(
                ws_client, message, raise_local=True
            )
        else:
            reply = await _send(ws_client, message, None)
            return reply.get("result", reply)
    except _no_answer_errors() as e:
        _no_answer(message, e)
    except HomeAssistantCommandError as e:
        _log_refusal(message, e, expected_error_codes)
        raise
    return _template_verdict(message, verdict, expected_error_codes)


async def send_enveloped(
    client: HomeAssistantClient,
    message: dict[str, Any],
    *,
    expected_error_codes: frozenset[str] = frozenset(),
    listen: float | None = None,
) -> dict[str, Any]:
    """:func:`send_ws_command` with Core's answer, or a local bug, returned as
    ``{"success": False, "error": ..., "error_code": ...}``."""
    ws_client = await _acquire(client, message)
    try:
        if message.get("type") == "render_template":
            return await client._handle_render_template(ws_client, message)
        result: dict[str, Any] = await _send(ws_client, message, listen)
        return result
    except _no_answer_errors() as e:
        _no_answer(message, e)
    except Exception as e:  # noqa: BLE001  # an answer or local bug is an envelope
        # Home Assistant's own answer (or a proxy's), or a local bug.
        _log_refusal(message, e, expected_error_codes)
        # Preserve HA's structured error code (e.g. ``not_found``) so callers
        # can distinguish HA's authoritative verdict from a transient failure
        # instead of only seeing the stringified message.
        fields = (
            e.refusal_fields()
            if isinstance(e, HomeAssistantCommandError)
            else {"error_code": getattr(e, "code", None)}
        )
        return {"success": False, "error": str(e), **fields}
