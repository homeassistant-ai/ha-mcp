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
from .coercion import ANSI_ESCAPE_RE
from .component_api import (
    component_serves,
    component_unusable_warning,
    get_component_caps,
)
from .helpers import exception_to_structured_error, raise_tool_error

CAPABILITY = "app_ingress"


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
    if not await component_serves(client, CAPABILITY):
        raise_tool_error(
            create_error_response(
                ErrorCode.COMPONENT_NOT_INSTALLED,
                component_unusable_warning(
                    await get_component_caps(client),
                    f"HA-MCP running as an app cannot open {name!r} through ingress",
                ),
                context=context,
                suggestions=[
                    f"Without the component, pass port= for a port {name!r} "
                    f"exposes (see ha_get_app(slug={slug!r}))",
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


def ingress_ws_messages(
    result: dict[str, Any], caller_capped: bool
) -> tuple[list[str], int, str, float]:
    """The app's WebSocket messages, as the direct route collects them."""
    collected = [ANSI_ESCAPE_RE.sub("", message) for message in result["messages"]]
    reason = result["close_reason"]
    if reason == "message_cap":
        reason = "message_limit" if caller_capped else "safety_ceiling"
    return collected, sum(map(len, collected)), reason, result["elapsed"]
