"""The in-process server's direct listener: its HTTP guards and sockets.

Built inside the worker's ha_mcp import window (#1904), so every ha_mcp helper
it needs is imported before that window closes.
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import logging
import os
import socket
import sys
from collections.abc import Callable
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from .const import BIND_HOST_ALL

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)


class DirectListener:
    """IPv6 guard and dual-stack sockets for the direct port's "Local network"."""

    def __init__(self, bind_host: str, port: int) -> None:
        """Load the bundled ha-mcp's listener helpers for ``bind_host``."""
        self._bind_host = bind_host
        self._port = port
        self._sockets: list[socket.socket] = []
        self._guard: Callable[[Any], Any] | None = None
        self._bind_sockets: Callable[[str, int], list[Any] | None] | None = None
        self._announce: Callable[[list[Any], str, int], None] | None = None
        if bind_host != BIND_HOST_ALL:
            return
        try:
            from ha_mcp.ipv6_lan_guard import (
                IPv6LanGuard,
                configured_allowed_networks,
            )
            from ha_mcp.listen_sockets import (
                announce_when_listening,
                wildcard_listen_sockets,
            )
        except ImportError:
            _LOGGER.info(
                "The bundled ha-mcp predates IPv6 listening: Local network "
                "accepts IPv4 clients only"
            )
            return
        allowed = configured_allowed_networks()
        self._guard = lambda app: IPv6LanGuard(app, allowed_networks=allowed)
        self._bind_sockets = wildcard_listen_sockets
        self._announce = announce_when_listening

    def wrap(self, app: Any) -> tuple[Any, bool]:
        """Return the app to serve and uvicorn's ``proxy_headers`` flag.

        "Local network" also listens on IPv6, which has no NAT, so the app is
        wrapped in the guard that keeps IPv6 to the local network (#2915). The
        guard re-applies proxy-header handling after its own check, so
        uvicorn's is turned off.
        """
        if self._guard is None:
            return app, True
        return self._guard(app), False

    def bind(self) -> dict[str, Any]:
        """Return uvicorn ``serve()`` kwargs, binding IPv4 and IPv6 for "Local network"."""
        if self._bind_sockets is None or self._announce is None:
            return {}
        sockets = self._bind_sockets(self._bind_host, self._port)
        if not sockets:
            return {}
        self._sockets = sockets
        self._announce(sockets, self._bind_host, self._port)
        return {"sockets": sockets}

    def close(self) -> None:
        """Release the sockets: uvicorn closes them only on a clean shutdown.

        A serve that exits early would otherwise hold the port into the next
        bring-up inside Home Assistant's long-lived process.
        """
        for sock in self._sockets:
            sock.close()


def default_host_origin_guard_off() -> None:
    """Turn fastmcp's Host/Origin (DNS-rebinding) guard off by default.

    fastmcp >= 3.4.3 ships it on, and it would 421 the direct listener on the
    Local network choice (0.0.0.0:9584), reached on arbitrary hosts. Default it
    off to match the CLI / add-on entry points. Guard only the import: a
    bundled ha-mcp old enough to lack the helper also predates the guard, so
    there is nothing to disable.
    """
    try:
        from ha_mcp.transport_security import ensure_host_origin_guard_default_off
    except ImportError:
        return
    ensure_host_origin_guard_default_off()


async def async_probe_loopback(port: int, timeout: float) -> bool | None:
    """Whether the server on loopback ``port`` answers an HTTP request.

    None when no connection opens; False when one opens but closes or stalls
    with no response: a package replaced on disk under the loaded server
    (#3335). Probes 127.0.0.1 regardless of bind host: a 0.0.0.0 bind still
    accepts on loopback, and the forwarding webhook only ever talks to loopback.
    """
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=timeout
        )
    except TimeoutError, OSError:
        return None
    try:
        writer.write(b"GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n")
        await writer.drain()
        head = await asyncio.wait_for(reader.readexactly(5), timeout=timeout)
    except TimeoutError, OSError, asyncio.IncompleteReadError:
        head = b""
    finally:
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), timeout=1.0)
    return head == b"HTTP/"


# A started server that accepts connections but answers no request for this
# long runs on a package replaced under it (#3335): only a restart helps.
UNANSWERED_SECONDS = 30.0
PROBE_TIMEOUT_SECONDS = 5.0


class LoopbackProbe:
    """Send the started server a request on loopback.

    A connect alone also succeeds when another process holds the port, which
    reported a dead server as running (#2915), and when the server drops every
    request (#3335). ``failure`` is set once no request has been answered for
    ``UNANSWERED_SECONDS``.
    """

    def __init__(self, port: int) -> None:
        """Probe ``port``."""
        self._port = port
        self._unanswered_since: float | None = None
        self.failure: str | None = None

    async def async_answered(self, hass: HomeAssistant) -> bool:
        """Return True if the server answered this probe's request."""
        answered = await async_probe_loopback(self._port, PROBE_TIMEOUT_SECONDS)
        if answered is not False:
            self._unanswered_since = None
            return bool(answered)
        now = hass.loop.time()
        if self._unanswered_since is None:
            self._unanswered_since = now
        elif now - self._unanswered_since >= UNANSWERED_SECONDS:
            self.failure = await hass.async_add_executor_job(
                unanswered_failure, self._port
            )
        return False


def unanswered_failure(port: int) -> str:
    """Say the server on ``port`` answers nothing, naming the loaded packages
    changed on disk since Home Assistant started (blocking: reads metadata)."""
    import psutil

    started = psutil.Process().create_time()
    loaded = {name.partition(".")[0] for name in list(sys.modules)}
    names = {
        dist
        for top, dists in importlib.metadata.packages_distributions().items()
        if top in loaded
        for dist in dists
    }
    changed = []
    for name in sorted(names):
        try:  # a package can be replaced again while this reads it
            dist = importlib.metadata.distribution(name)
            meta = next((f for f in dist.files or () if f.name == "METADATA"), None)
            if meta is not None and os.stat(meta.locate()).st_mtime > started:
                changed.append(f"{name} {dist.version}")
        except importlib.metadata.PackageNotFoundError, OSError:
            continue
    return (
        f"The HA-MCP in-process server accepts connections on port {port} but "
        "answers no request: a package it uses was replaced on disk after Home "
        "Assistant loaded it. Restart Home Assistant. Loaded packages changed "
        f"since Home Assistant started: {', '.join(changed) or 'none found'}."
    )
