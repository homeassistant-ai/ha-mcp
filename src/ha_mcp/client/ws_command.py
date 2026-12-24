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

from ..error_wording import names_exception_class
from .exceptions import (
    NO_ANSWER_ERRORS,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
    TemplateRenderError,
    TemplateRenderTimeout,
    websocket_close_error_type,
)
from .websocket_log import frame_for_log

if TYPE_CHECKING:
    from .rest_client import HomeAssistantClient

logger = logging.getLogger(__name__)

# How long past a render's own timeout the client waits for Core's verdict.
RENDER_VERDICT_GRACE_S = 2.0

RENDER_NO_VERDICT = "Event timeout - template result not received"

RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS = (
    "No template result from Home Assistant. With report_errors=false Home "
    "Assistant does not report a failed render (it only writes the error to "
    "its own log), so the template most likely failed. Retry with "
    "report_errors=true to get the error."
)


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
    return next((e for e in candidates if names_exception_class(e)), first)


async def _read_render_verdict(
    queue: asyncio.Queue[dict[str, Any]],
    wait: float,
    report_errors: bool,
) -> dict[str, Any]:
    """Read ``render_template`` events up to the render's verdict: Core's result
    event, with the ``warnings`` sent before it, or the failure raised."""
    warnings: list[str] = []
    try:
        async with asyncio.timeout(wait):
            while True:
                event = (await queue.get()).get("event") or {}
                if "result" in event:
                    return {**event, "warnings": warnings} if warnings else event
                error = event.get("error")
                if not isinstance(error, str):
                    logger.debug("render_template: unrecognised event %r", event)
                    continue
                if event.get("level") == "ERROR":
                    raise TemplateRenderError(
                        _pick_render_error(error, queue), warnings=warnings
                    )
                if error not in warnings:
                    warnings.append(error)
    except TimeoutError as e:
        raise TemplateRenderTimeout(
            RENDER_NO_VERDICT
            if report_errors
            else RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS,
            warnings,
        ) from e
    except asyncio.QueueShutDown as e:
        raise HomeAssistantConnectionError(
            "WebSocket connection to Home Assistant closed while rendering the template"
        ) from e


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


async def render_verdict(ws_client: Any, message: dict[str, Any]) -> dict[str, Any]:
    """Render a template, keeping the errors and warnings HA reports.

    ``render_template`` opens a subscription. With ``report_errors`` HA sends
    each template error or warning as an ``{"error", "level"}`` event,
    possibly before the result frame (#2522). The first ERROR event or
    ``{"result", "listeners"}`` event is the render's verdict; WARNING
    events seen before it come in ``warnings`` whatever the outcome. Without
    ``report_errors`` HA only logs a failed render and never sends a verdict,
    so the wait runs out. The subscription is released in every case, or HA
    keeps re-rendering the template on every relevant state change for the
    life of the socket.

    A failed render and Core's refusal of the command raise
    ``TemplateRenderError``, a wait that ran out ``TemplateRenderTimeout``. A
    lost connection and a fault on this side propagate as themselves.
    """
    template_timeout = message.get("timeout", 3)
    report_errors = message.get("report_errors", True)
    params: dict[str, Any] = {
        "template": message.get("template"),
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
        raise TemplateRenderError(
            str(e).removeprefix("subscribe_command('render_template') failed: "),
            e.code,
            translation_key=e.translation_key,
            translation_domain=e.translation_domain,
            translation_placeholders=e.translation_placeholders,
            empty_error_message=e.empty_error_message,
        ) from e
    except TimeoutError as e:
        # Template-level, not transport-level: the wait budget here is the
        # caller's own ``timeout`` (default 3s) plus ``RENDER_VERDICT_GRACE_S``, and a
        # template that is merely slow to render leaves the socket healthy.
        # Deliberately NOT treated as a dead transport, unlike the 30s
        # round-trip ``HomeAssistantCommandTimeout`` in ``send_command``.
        raise TemplateRenderTimeout(RENDER_NO_VERDICT) from e

    try:
        return await _read_render_verdict(
            queue, template_timeout + RENDER_VERDICT_GRACE_S, report_errors
        )
    finally:
        await ws_client.release_subscription(sub_id)


async def _answer(
    client: HomeAssistantClient,
    message: dict[str, Any],
    expected_error_codes: frozenset[str],
    listen: float | None = None,
) -> Any:
    """What Core answers ``message`` with; see :func:`send_ws_command`."""
    ws_client = await _acquire(client, message)
    # A command is sent once: once it went out, Home Assistant may have run it,
    # so no failure below is retried.
    try:
        if message.get("type") == "render_template":
            return await render_verdict(ws_client, message)
        reply = await _send(ws_client, message, listen)
    except NO_ANSWER_ERRORS as e:
        _no_answer(message, e)
    except TemplateRenderError as e:
        # A failed render or Core's refusal of the command: every caller
        # reports either, so the log has it at debug only.
        logger.debug("render_template failed: %s", e)
        raise
    except HomeAssistantCommandError as e:
        _log_refusal(message, e, expected_error_codes)
        raise
    return reply if listen is not None else reply.get("result", reply)


async def send_ws_command(
    client: HomeAssistantClient,
    message: dict[str, Any],
    *,
    expected_error_codes: frozenset[str] = frozenset(),
    listen: float | None = None,
) -> Any:
    """Send ``message`` and return the ``result`` Core answers with.

    Core's refusal raises ``HomeAssistantCommandError`` with its code, a failure
    to send or to get an answer raises the transport error, and a local bug
    raises as itself. A refusal whose code is in ``expected_error_codes`` is an
    answer the caller handles, so it is logged at debug, not error.
    ``render_template`` returns Core's result event (``result``, ``listeners``)
    with any ``warnings``; see :func:`render_verdict` for how it fails.

    With ``listen``, for a command that sends events on its own id: a dict of
    Core's ``result`` beside the ``events`` of that many seconds after its
    answer, ``events_dropped`` and ``held_subscription``, as
    ``send_command_collecting`` returns them. A render ignores it: its
    subscription ends with the first result.
    """
    reply = await _answer(client, message, expected_error_codes, listen)
    if listen is None:
        return reply
    return {key: value for key, value in reply.items() if key != "success"}


async def send_enveloped(
    client: HomeAssistantClient,
    message: dict[str, Any],
    *,
    expected_error_codes: frozenset[str] = frozenset(),
    listen: float | None = None,
) -> dict[str, Any]:
    """:func:`send_ws_command` with Core's refusal, or a local bug, returned as
    ``{"success": False, "error": ..., "error_code": ...}``. A render without a
    verdict has ``no_verdict`` in place of the code. A local bug in one has
    ``client_error``, so the tool does not blame the template for it."""
    is_render = message.get("type") == "render_template"
    template = {"template": message.get("template")} if is_render else {}
    options: dict[str, Any] = {}
    if expected_error_codes:
        options["expected_error_codes"] = expected_error_codes
    if listen is not None:
        options["listen"] = listen
    try:
        answer = await client.run_ws_command(message, **options)
    except NO_ANSWER_ERRORS:
        raise
    except TemplateRenderTimeout as e:
        fields: dict[str, Any] = {"no_verdict": True}
        failure: Exception = e
    except HomeAssistantCommandError as e:
        fields, failure = e.refusal_fields(), e
    except Exception as e:
        logger.exception("WebSocket command failed on the client side")
        fields = {"client_error": True} if is_render else {"error_code": None}
        failure = e
    else:
        if is_render or listen is not None:
            return {"success": True, **template, **answer}
        return {"success": True, "result": answer}
    if warnings := getattr(failure, "warnings", None):
        fields["warnings"] = warnings
    return {"success": False, "error": str(failure), **fields, **template}
