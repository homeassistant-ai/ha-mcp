"""An app's web UI, reached from inside the HA-MCP app through the component.

Supervisor opens ingress sessions only for Core, and drops an app's
``supervisor/*`` commands, so the app cannot use ingress natively. The
component's ``ha_mcp_tools/app_ingress`` opens the session in Core and sends the
request through Core's own ingress view. Without the component the app has no
ingress route; an app's own exposed port still works.
"""

from __future__ import annotations

import base64
from typing import Any

import httpx

from ..client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response
from .addon_connection_hints import (
    add_supervisor_error_suggestions,
    addon_connection_failure_suggestions,
)
from .addon_ws_messages import MAX_RESPONSE_SIZE, WsCall, WsSession
from .component_advice import component_unusable_warning
from .component_api import component_serves, get_component_caps
from .helpers import exception_to_structured_error, raise_tool_error

CAPABILITY = "app_ingress"
# Bytes both ways (WebSocket frames, subprotocols, queued sends, a binary request
# body): a WebSocket call or a body_base64 needs it.
FRAMES_CAPABILITY = "app_ingress_frames"


async def ask_app_ingress(
    client: HomeAssistantClient,
    addon: dict[str, Any],
    path: str,
    timeout: float,
    **params: Any,
) -> dict[str, Any]:
    """The component's answer for one request. A refused WebSocket handshake
    is returned (``handshake``) for the caller to report; every other failure
    raises."""
    slug = addon["slug"]
    name = addon.get("name", slug)
    context = {"slug": slug, "path": path}
    needs_bytes = params.get("websocket") or "body_base64" in params
    capability = FRAMES_CAPABILITY if needs_bytes else CAPABILITY
    if not await component_serves(client, capability):
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_NOT_INSTALLED,
                component_unusable_warning(
                    await get_component_caps(client),
                    f"HA-MCP running as an app cannot open {name!r} through ingress",
                ),
                context=context,
                suggestions=[
                    (
                        f"Without the component, pass port= for a port {name!r} "
                        f"exposes (see ha_get_app(slug={slug!r}))"
                    ),
                ],
            )
        )
    try:
        reply = await client.send_websocket_message(
            {
                "type": f"ha_mcp_tools/{CAPABILITY}",
                "slug": slug,
                "path": path,
                "timeout": timeout,
                # Core answers once the app has, or once the call timed out.
                "_wait_timeout": timeout + 15,
                **params,
            }
        )
    except HomeAssistantConnectionError as exc:
        exception_to_structured_error(exc, context=context)
    if not reply.get("success"):
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"The ha_mcp_tools component refused the request to {name!r}: "
                f"{reply.get('error')}",
                context=context,
            )
        )
    result: dict[str, Any] = reply["result"]
    if result.get("unavailable"):
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                "Home Assistant reports no Supervisor, so it has no ingress.",
                context=context,
            )
        )
    if "error" not in result or result.get("handshake"):
        return result
    if result.get("timeout"):
        raise_tool_error(
            create_error_response(
                ErrorCode.TIMEOUT_OPERATION,
                f"Operation 'app (add-on) API call to {name!r}' timed out after "
                f"{timeout}s",
                context={**context, "timeout_seconds": timeout},
                suggestions=addon_connection_failure_suggestions(
                    client, None, slug, timed_out=True
                ),
            )
        )
    if result.get("supervisor") or "status" in result:
        error = create_error_response(
            ErrorCode.SERVICE_CALL_FAILED, result["error"], context=context
        )
        add_supervisor_error_suggestions(error["error"])
        raise_tool_error(error)
    raise_tool_error(
        create_error_response(
            ErrorCode.CONNECTION_FAILED, result["error"], context=context
        )
    )
    return result  # unreachable: raise_tool_error always raises


def ingress_http_response(
    result: dict[str, Any], method: str, url: str
) -> httpx.Response:
    """The app's HTTP answer, as the direct route receives one."""
    body = result.get("body", "")
    content = base64.b64decode(body) if result.get("base64") else body.encode()
    return httpx.Response(
        result["status"],
        headers=result.get("headers") or [],
        content=content,
        request=httpx.Request(method, url),
    )


async def ask_app_ingress_ws(
    client: HomeAssistantClient, addon: dict[str, Any], path: str, call: WsCall
) -> dict[str, Any]:
    """The component's answer for one WebSocket session. The component sends
    its first frame on connect, so the body leads the frames to send."""
    first = [] if call.body is None else [call.body]
    send = [
        {"text": frame}
        if isinstance(frame, str)
        else {"base64": base64.b64encode(frame).decode()}
        for frame in [*first, *(call.send or [])]
    ]
    reply = await ask_app_ingress(
        client,
        addon,
        path,
        call.timeout,
        websocket=True,
        wait_for_close=call.wait_for_close,
        message_cap=call.collection_cap,
        max_bytes=MAX_RESPONSE_SIZE,
        headers=call.headers,
        protocols=call.subprotocols or [],
        send=send,
    )
    if "sent" in reply:
        reply["body_sent"] = reply["sent"] >= len(first)
        reply["sent"] = max(0, reply["sent"] - len(first))
    return reply


def ingress_ws_session(result: dict[str, Any]) -> WsSession:
    """The app's WebSocket session, as the direct route collects it."""
    frames: list[str | bytes] = [
        base64.b64decode(message["base64"]) if "base64" in message else message["text"]
        for message in result["messages"]
    ]
    return WsSession(
        frames,
        result["close_reason"],
        result["elapsed"],
        result["sent"],
        result["protocol"],
        result["body_sent"],
    )
