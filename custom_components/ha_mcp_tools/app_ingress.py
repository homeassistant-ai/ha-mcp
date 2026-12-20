"""One request to an app's web UI through Core's own ingress view.

An app's credential cannot open an ingress session: Supervisor creates one only
for Core, and its proxy drops an app's ``supervisor/*`` commands. The component
runs in Core, so it asks for the session as Core's ``supervisor/ingress/session``
command does, for the connection's user, and sends the request to Core's
``/api/hassio_ingress`` view, which adds the ingress headers itself.
"""

import asyncio
import base64
import contextlib
import re
import time
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers.hassio import is_hassio

from .component_command import ComponentCommand
from .loopback_url import derive_loopback_url

# HA-MCP's bounds on what one call carries back.
MAX_BODY_BYTES = 16 * 1024 * 1024
MAX_WS_MESSAGES = 1000
MAX_WS_MESSAGE_BYTES = 5 * 1024 * 1024
# A queued frame goes once nothing has arrived for this long since the
# previous send or frame; the longer silence ends collection when the caller
# does not wait for the close.
SEND_QUIET_SECONDS = 1.0
SILENCE_SECONDS = 2.0
# The answer is decoded here, so its framing headers no longer describe it.
_FRAMING_HEADERS = frozenset(
    {"content-encoding", "content-length", "transfer-encoding"}
)


def _stop_reason(
    msg: dict[str, Any], start: float, count: int, size: int
) -> str | None:
    if time.monotonic() - start >= msg["timeout"]:
        return "timeout"
    if count >= msg["message_cap"]:
        return "message_cap"
    if size >= msg["max_bytes"]:
        return "size_limit"
    return None


def _wait(msg: dict[str, Any], start: float, sending: bool) -> float:
    """How long to wait for the app: ``SEND_QUIET_SECONDS`` of quiet sends the
    next queued frame; without ``wait_for_close``, ``SILENCE_SECONDS`` ends."""
    remaining: float = msg["timeout"] - (time.monotonic() - start)
    if sending:
        return min(remaining, SEND_QUIET_SECONDS)
    return remaining if msg["wait_for_close"] else min(remaining, SILENCE_SECONDS)


async def _sent(ws: Any, frame: dict[str, str], seconds: float) -> bool:
    """Send one queued frame; False once the app has closed the connection.
    A peer that stops reading blocks a large send, so ``seconds`` bounds it
    (TimeoutError)."""
    try:
        async with asyncio.timeout(seconds):
            if "text" in frame:
                await ws.send_str(frame["text"])
            else:
                await ws.send_bytes(base64.b64decode(frame["base64"], validate=True))
    except ConnectionResetError:
        return False
    return True


def _received(frame: Any) -> tuple[dict[str, str], int] | None:
    """A data frame as the reply carries it, with its size; None otherwise."""
    from aiohttp import WSMsgType

    if frame.type is WSMsgType.TEXT:
        return {"text": frame.data}, len(frame.data)
    if frame.type is WSMsgType.BINARY:
        return {"base64": base64.b64encode(frame.data).decode()}, len(frame.data)
    return None


async def _collect(ws: Any, msg: dict[str, Any], start: float) -> dict[str, Any]:
    from aiohttp import WSMsgType

    closed = (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.CLOSING, WSMsgType.ERROR)
    pending = msg["send"]
    sent = 0
    # A handshake that used the whole budget leaves nothing to send in.
    if pending and (left := msg["timeout"] - (time.monotonic() - start)) > 0:
        with contextlib.suppress(TimeoutError):
            sent = int(await _sent(ws, pending[0], left))
    messages: list[dict[str, str]] = []
    size = 0
    while (reason := _stop_reason(msg, start, len(messages), size)) is None:
        sending = sent < len(pending)
        try:
            frame = await asyncio.wait_for(ws.receive(), _wait(msg, start, sending))
        except TimeoutError:
            if not sending:
                reason = "timeout" if msg["wait_for_close"] else "silence"
                break
            if _stop_reason(msg, start, len(messages), size) is not None:
                continue
            try:
                left = msg["timeout"] - (time.monotonic() - start)
                if not await _sent(ws, pending[sent], left):
                    reason = "server_closed"
                    break
            except TimeoutError:
                reason = "timeout"
                break
            sent += 1
            continue
        if frame.type in closed:
            reason = "server_closed"
            break
        if (data := _received(frame)) is not None:
            messages.append(data[0])
            size += data[1]
    return {
        "messages": messages,
        "total_size": size,
        "close_reason": reason,
        "elapsed": round(time.monotonic() - start, 2),
        "protocol": ws.protocol,
        "sent": sent,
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
    start = time.monotonic()
    if msg.get("websocket"):
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    target,
                    headers=headers,
                    protocols=msg["protocols"],
                    max_msg_size=MAX_WS_MESSAGE_BYTES,
                ),
                10,
            )
            async with ws:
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
        data=base64.b64decode(msg["body_base64"], validate=True)
        if "body_base64" in msg
        else msg["body"].encode()
        if "body" in msg
        else None,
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


async def _app_ingress(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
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
    # The caller's own cookies go first: a stale session among them loses to
    # the new one, which Supervisor reads last.
    headers["Cookie"] = "; ".join(
        [*headers.getall("Cookie", []), f"ingress_session={ingress}"]
    )
    msg["headers"] = headers
    try:
        return await _request(hass, f"{base}{app.ingress_entry}/{msg['path']}", msg)
    except TimeoutError:
        return {"error": "timeout", "timeout": True}
    except ClientError as exc:
        return {"error": f"Core's ingress view could not be reached: {exc}"}


FLAGS: tuple[str, ...] = (
    # Ingress supports two-way WebSocket frames, subprotocols, queued sends and raw HTTP bodies.
    "app_ingress_frames",
)

COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="app_ingress",
        schema={
            vol.Required("slug"): vol.Match(
                re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_.-]*\Z")
            ),
            vol.Required("path"): str,
            # Any HTTP method token: Core's ingress view answers one it
            # does not take.
            vol.Optional("method", default="GET"): vol.Match(
                re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
            ),
            vol.Optional("headers"): {str: str},
            vol.Exclusive("body", "body"): str,
            vol.Exclusive("body_base64", "body"): str,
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
            vol.Optional("protocols", default=list): [str],
            vol.Optional("send", default=list): [
                vol.Any({vol.Required("text"): str}, {vol.Required("base64"): str})
            ],
        },
        handler=_app_ingress,
        capability="app_ingress",
    ),
)
