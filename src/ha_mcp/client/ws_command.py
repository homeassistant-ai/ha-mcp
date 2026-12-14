"""Sending a WebSocket command to Home Assistant.

``send_ws_command`` returns Core's ``result`` and lets Core's refusal
(``HomeAssistantCommandError``) propagate with its code, so a caller either
lets it reach the user or catches it on purpose. ``send_enveloped`` is the
older ``{"success": False, ...}`` reply that ``send_websocket_message`` keeps
for callers that have not moved yet.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any, NoReturn

from .exceptions import (
    NO_ANSWER_ERRORS,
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

# How long past a render's own timeout the client waits for Core's verdict.
RENDER_VERDICT_GRACE_S = 2.0

RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS = (
    "No template result from Home Assistant. With report_errors=false Home "
    "Assistant does not report a failed render (it only writes the error to "
    "its own log), so the template most likely failed. Retry with "
    "report_errors=true to get the error."
)


def _is_typed_template_error(error: str) -> bool:
    """True for ``"UndefinedError: ..."``-style messages that name the class."""
    name = error.partition(": ")[0]
    return name.isidentifier() and name.endswith(("Error", "Exception"))


def _pick_render_error(first: str, queue: asyncio.Queue[dict[str, Any]]) -> str:
    """Choose the clearest of the ERROR events already queued after ``first``.

    One failure can arrive as several events: an undefined attribute is
    reported once bare (``'dict object' has no attribute 'split'``) and once
    with its class (``UndefinedError: ...``). The class-named one is kept.
    """
    candidates = [first]
    while True:
        try:
            event = queue.get_nowait().get("event") or {}
        except asyncio.QueueEmpty, asyncio.QueueShutDown:
            break
        error = event.get("error")
        if event.get("level") == "ERROR" and isinstance(error, str):
            candidates.append(error)
    return next((e for e in candidates if _is_typed_template_error(e)), first)


async def _read_render_verdict(
    queue: asyncio.Queue[dict[str, Any]],
    template: Any,
    wait: float,
    report_errors: bool,
) -> dict[str, Any]:
    """Read ``render_template`` events up to the render's verdict."""
    warnings: list[str] = []
    try:
        async with asyncio.timeout(wait):
            while True:
                event = (await queue.get()).get("event") or {}
                if "result" in event:
                    response: dict[str, Any] = {
                        "success": True,
                        "result": event["result"],
                        "template": template,
                        "listeners": event.get("listeners", {}),
                    }
                    break
                error = event.get("error")
                if not isinstance(error, str):
                    logger.debug("render_template: unrecognised event %r", event)
                    continue
                if event.get("level") == "ERROR":
                    response = {
                        "success": False,
                        "error": _pick_render_error(error, queue),
                        "template": template,
                    }
                    break
                if error not in warnings:
                    warnings.append(error)
    except TimeoutError:
        response = {
            "success": False,
            "error": (
                "Event timeout - template result not received"
                if report_errors
                else RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS
            ),
            "no_verdict": True,
            "template": template,
        }
    except asyncio.QueueShutDown as e:
        raise HomeAssistantConnectionError(
            "WebSocket connection to Home Assistant closed while rendering the template"
        ) from e
    if warnings:
        response["warnings"] = warnings
    return response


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


async def render_verdict(ws_client: Any, message: dict[str, Any]) -> dict[str, Any]:
    """Render a template, keeping the errors and warnings HA reports.

    ``render_template`` opens a subscription. With ``report_errors`` HA sends
    each template error or warning as an ``{"error", "level"}`` event,
    possibly before the result frame (#2522). The first ERROR event or
    ``{"result", "listeners"}`` event is the render's verdict; WARNING
    events seen before it are returned in ``warnings`` whatever the
    outcome. Without ``report_errors`` HA only logs a failed render and
    never sends a verdict, so the wait runs out (``no_verdict``). The
    subscription is released in every case, or HA keeps re-rendering the
    template on every relevant state change for the life of the socket.

    Core's refusal of the command and a wait that ran out come back as a
    ``success: False`` verdict. A lost connection and a fault on this side
    propagate as themselves, for the caller to classify.
    """
    template = message.get("template")
    template_timeout = message.get("timeout", 3)
    report_errors = message.get("report_errors", True)
    params: dict[str, Any] = {
        "template": template,
        "timeout": template_timeout,
        "report_errors": report_errors,
    }
    if message.get("strict"):
        params["strict"] = True
    if message.get("variables") is not None:
        params["variables"] = message["variables"]

    try:
        sub_id, queue = await ws_client.subscribe_command(
            "render_template",
            _wait_timeout=template_timeout + RENDER_VERDICT_GRACE_S,
            **params,
        )
    except HomeAssistantCommandError as e:
        # A rejection of the command itself: the render exceeded its
        # timeout, or the template/variables failed HA's schema.
        return {
            "success": False,
            "error": str(e).removeprefix(
                "subscribe_command('render_template') failed: "
            ),
            **e.refusal_fields(),
            "template": template,
        }
    except TimeoutError:
        # Template-level, not transport-level: the wait budget here is the
        # caller's own ``timeout`` (default 3s) plus ``RENDER_VERDICT_GRACE_S``, and a
        # template that is merely slow to render leaves the socket healthy.
        # Deliberately NOT treated as a dead transport, unlike the 30s
        # round-trip ``HomeAssistantCommandTimeout`` in ``send_command``.
        return {
            "success": False,
            "error": "Event timeout - template result not received",
            "no_verdict": True,
            "template": template,
        }

    try:
        return await _read_render_verdict(
            queue,
            template,
            template_timeout + RENDER_VERDICT_GRACE_S,
            report_errors,
        )
    finally:
        await ws_client.release_subscription(sub_id)


async def _render_envelope(ws_client: Any, message: dict[str, Any]) -> dict[str, Any]:
    """:func:`render_verdict` for the envelope path. A lost connection goes to
    the caller's fail-loud policy (#1947): an envelope would route a transport
    death around it. A fault on this side is flagged ``client_error``, so the
    tool does not present it as an error in the caller's template."""
    try:
        return await render_verdict(ws_client, message)
    except NO_ANSWER_ERRORS:
        raise
    except Exception as e:
        logger.exception("render_template failed on the client side")
        return {
            "success": False,
            "error": str(e),
            "client_error": True,
            "template": message.get("template"),
        }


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
            # A subscription; see ``render_verdict``. A fault on this side
            # propagates as itself.
            verdict = await render_verdict(ws_client, message)
        else:
            reply = await _send(ws_client, message, None)
            return reply.get("result", reply)
    except NO_ANSWER_ERRORS as e:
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
            return await _render_envelope(ws_client, message)
        result: dict[str, Any] = await _send(ws_client, message, listen)
        return result
    except NO_ANSWER_ERRORS as e:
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
