"""One request to an app's web UI through Core's own ingress view.

An app's credential cannot open an ingress session: Supervisor creates one only
for Core, and its proxy drops an app's ``supervisor/*`` commands. The component
runs in Core, so it asks for the session as Core's ``supervisor/ingress/session``
command does, for the connection's user, and sends the request to Core's
``/api/hassio_ingress`` view, which adds the ingress headers itself.
"""

import asyncio
import base64
import re
import time
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

from .loopback_url import derive_loopback_url

# HA-MCP's bounds on what one call carries back.
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_WS_MESSAGES = 1000
MAX_WS_MESSAGE_BYTES = 5 * 1024 * 1024
# The answer is decoded here, so its framing headers no longer describe it.
_FRAMING_HEADERS = frozenset(
    {"content-encoding", "content-length", "transfer-encoding"}
)


async def _collect(ws: Any, msg: dict[str, Any], start: float) -> dict[str, Any]:
    from aiohttp import WSMsgType

    messages: list[str] = []
    size = 0
    cap = msg["message_cap"]
    timeout = msg["timeout"]
    wait_for_close = msg["wait_for_close"]
    while True:
        remaining = timeout - (time.monotonic() - start)
        if remaining <= 0:
            reason = "timeout"
            break
        if len(messages) >= cap:
            reason = "message_cap"
            break
        if size >= msg["max_bytes"]:
            reason = "size_limit"
            break
        try:
            frame = await asyncio.wait_for(
                ws.receive(), remaining if wait_for_close else min(remaining, 2.0)
            )
        except TimeoutError:
            reason = "timeout" if wait_for_close else "silence"
            break
        if frame.type in (
            WSMsgType.CLOSE,
            WSMsgType.CLOSED,
            WSMsgType.CLOSING,
            WSMsgType.ERROR,
        ):
            reason = "server_closed"
            break
        if frame.type is WSMsgType.TEXT:
            messages.append(frame.data)
            size += len(frame.data)
    return {
        "messages": messages,
        "total_size": size,
        "close_reason": reason,
        "elapsed": round(time.monotonic() - start, 2),
    }


async def _request(
    hass: HomeAssistant, url: str, msg: dict[str, Any]
) -> dict[str, Any]:
    from aiohttp import ClientTimeout, WSServerHandshakeError
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    from yarl import URL

    _, verify_ssl = derive_loopback_url(hass)
    session = async_get_clientsession(hass, verify_ssl=verify_ssl is not False)
    target = URL(url, encoded=True)
    headers = msg.get("headers") or {}
    body = msg.get("body")
    start = time.monotonic()
    if msg.get("websocket"):
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    target,
                    headers=headers,
                    max_msg_size=MAX_WS_MESSAGE_BYTES,
                ),
                10,
            )
            async with ws:
                if body is not None:
                    await ws.send_str(body)
                return await _collect(ws, msg, start)
        except WSServerHandshakeError as exc:
            return {
                "error": f"The app refused the WebSocket handshake: {exc.message}",
                "status": exc.status,
                "handshake": True,
            }
    async with session.request(
        msg["method"],
        target,
        headers=headers,
        data=body.encode() if body is not None else None,
        timeout=ClientTimeout(total=msg["timeout"]),
        allow_redirects=False,
    ) as response:
        raw = b""
        # read(n) returns what has arrived so far; a chunked answer needs more.
        while len(raw) <= MAX_BODY_BYTES and (
            chunk := await response.content.read(MAX_BODY_BYTES + 1 - len(raw))
        ):
            raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            return {
                "error": "The app's answer exceeds HA-MCP's size limit.",
                "status": response.status,
            }
        reply: dict[str, Any] = {
            "status": response.status,
            "headers": [
                [name, value]
                for name, value in response.headers.items()
                if name.lower() not in _FRAMING_HEADERS
            ],
        }
    try:
        reply["body"] = raw.decode()
    except UnicodeDecodeError:
        reply["body"] = base64.b64encode(raw).decode()
        reply["base64"] = True
    return reply


async def _prepare(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if not is_hassio(hass):
        return {"unavailable": True}
    from aiohasupervisor import SupervisorError
    from aiohasupervisor.models import CreateSessionOptions
    from aiohttp import ClientError
    from homeassistant.components.hassio import get_supervisor_client
    from multidict import CIMultiDict

    client = get_supervisor_client(hass)
    try:
        app = await client.addons.addon_info(msg["slug"])
        if not app.ingress or not app.ingress_entry:
            return {"error": f"App {msg['slug']} has no ingress.", "status": 400}
        ingress = await client.ingress.create_session(
            CreateSessionOptions(user_id=msg["ha_mcp_context"].user_id)
        )
    except SupervisorError as exc:
        return {"error": str(exc) or type(exc).__name__, "supervisor": True}
    base, _ = derive_loopback_url(hass)
    headers = CIMultiDict(msg.get("headers") or {})
    headers["Cookie"] = f"ingress_session={ingress}"
    msg["headers"] = headers
    try:
        return await _request(hass, f"{base}{app.ingress_entry}/{msg['path']}", msg)
    except TimeoutError:
        return {"error": "timeout", "timeout": True}
    except ClientError as exc:
        return {"error": f"Core's ingress view could not be reached: {exc}"}


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    return [
        (
            {
                vol.Required("type"): "ha_mcp_tools/app_ingress",
                vol.Required("slug"): vol.Match(
                    re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*\Z")
                ),
                vol.Required("path"): str,
                vol.Optional("method", default="GET"): vol.In(
                    ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
                ),
                vol.Optional("headers"): {str: str},
                vol.Optional("body"): str,
                vol.Optional("timeout", default=30): vol.All(
                    vol.Coerce(float), vol.Range(min=1, max=600)
                ),
                vol.Optional("websocket", default=False): bool,
                vol.Optional("wait_for_close", default=True): bool,
                vol.Optional("message_cap", default=MAX_WS_MESSAGES): vol.All(
                    int, vol.Range(min=0, max=MAX_WS_MESSAGES)
                ),
                vol.Optional("max_bytes", default=MAX_BODY_BYTES): vol.All(
                    int, vol.Range(min=1, max=MAX_BODY_BYTES)
                ),
            },
            lambda hass, msg, **result: result,
            _prepare,
        )
    ]
