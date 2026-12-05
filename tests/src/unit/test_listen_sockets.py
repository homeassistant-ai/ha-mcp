"""The IPv4 wildcard bind host also accepts IPv6 clients (issue #2915)."""

from __future__ import annotations

import errno
import logging
import runpy
import socket
import sys
from pathlib import Path
from typing import Any

import pytest
import pytest_socket

from ha_mcp import listen_sockets

from ._core_client import free_port

# These tests run their own listener on the loopback interface; Core's test
# plugin blocks sockets unless a test asks for them, as its own HTTP clients do.
pytestmark = pytest.mark.usefixtures("socket_enabled")

_APP_DIR = Path(__file__).parents[3] / "homeassistant-addon"
# In the image start.py imports its sibling modules from ``/``.
sys.path.insert(0, str(_APP_DIR))
try:
    _START = runpy.run_path(
        str(_APP_DIR / "start.py"), run_name="addon_start_listen_sockets"
    )
finally:
    sys.path.remove(str(_APP_DIR))


@pytest.fixture
def ipv6_loopback(socket_enabled: None) -> None:
    """Skip on a machine with no IPv6 loopback to connect over."""
    try:
        socket.create_server(("::1", 0), family=socket.AF_INET6).close()
    except OSError:
        pytest.skip("IPv6 loopback unavailable on this machine")


def _connects(address: str, port: int) -> bool:
    try:
        socket.create_connection((address, port), timeout=2).close()
    except OSError:
        return False
    return True


@pytest.mark.usefixtures("ipv6_loopback")
def test_wildcard_host_accepts_ipv4_and_ipv6_clients() -> None:
    # Core's test plugin allows connections to 127.0.0.1 only.
    pytest_socket.socket_allow_hosts(["127.0.0.1", "::1"])
    port = free_port()
    sockets = listen_sockets.wildcard_listen_sockets("0.0.0.0", port)
    assert sockets is not None
    try:
        for sock in sockets:
            sock.listen()
        assert _connects("127.0.0.1", port)
        assert _connects("::1", port)
    finally:
        for sock in sockets:
            sock.close()


def test_port_in_use_is_reported_not_skipped() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("0.0.0.0", 0))
        taken.listen()
        with pytest.raises(OSError):
            listen_sockets.wildcard_listen_sockets("0.0.0.0", taken.getsockname()[1])


@pytest.mark.parametrize(
    "failure",
    ["socket", "bind"],
    ids=["ipv6-unsupported", "ipv6-address-unavailable"],
)
def test_machine_without_ipv6_still_serves_ipv4(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    class _NoIPv6Socket(listen_sockets.ListenSocket):
        def __init__(self, family: int = -1, *args: Any, **kwargs: Any) -> None:
            if failure == "socket" and family == socket.AF_INET6:
                raise OSError(errno.EAFNOSUPPORT, "Address family not supported")
            super().__init__(family, *args, **kwargs)

        def bind(self, address: Any) -> None:
            if failure == "bind" and self.family == socket.AF_INET6:
                raise OSError(errno.EADDRNOTAVAIL, "Cannot assign requested address")
            super().bind(address)

    monkeypatch.setattr(listen_sockets, "ListenSocket", _NoIPv6Socket)
    port = free_port()
    sockets = listen_sockets.wildcard_listen_sockets("0.0.0.0", port)
    assert sockets is not None
    try:
        assert [sock.family for sock in sockets] == [socket.AF_INET]
        sockets[0].listen()
        assert _connects("127.0.0.1", port)
    finally:
        for sock in sockets:
            sock.close()


@pytest.mark.usefixtures("ipv6_loopback")
def test_startup_line_logged_when_every_socket_serves(
    caplog: pytest.LogCaptureFixture,
) -> None:
    port = free_port()
    sockets = listen_sockets.wildcard_listen_sockets("0.0.0.0", port)
    assert sockets is not None and len(sockets) == 2
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    line = f"Uvicorn running on http://0.0.0.0:{port} (Press CTRL+C to quit)"
    try:
        listen_sockets.announce_when_listening(sockets, "0.0.0.0", port)
        sockets[0].listen()
        assert line not in caplog.text, "logged before every socket served"
        sockets[1].listen()
        assert caplog.text.count(line) == 1
    finally:
        for sock in sockets:
            sock.close()


def test_specific_host_is_left_to_uvicorn() -> None:
    assert listen_sockets.wildcard_listen_sockets("127.0.0.1", free_port()) is None


def _configure_cloudflare_access(monkeypatch: pytest.MonkeyPatch) -> None:
    from ha_mcp.config import get_global_settings

    settings = get_global_settings()
    monkeypatch.setattr(settings, "cloudflare_access_team_domain", "myteam")
    monkeypatch.setattr(settings, "cloudflare_access_audience", "aud")


async def _spoofed_ingress_status(middleware: list[Any]) -> int:
    """A loopback proxy forwarding a Cloudflare request that claims to come
    from ingress through X-Forwarded-For; 200 when it reached the app."""

    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    for layer in reversed(middleware):
        app = layer.cls(app, *layer.args, **layer.kwargs)
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request"}

    headers = [(b"cf-ray", b"1"), (b"x-forwarded-for", b"172.30.32.2")]
    scope = {
        "type": "http",
        "path": "/p",
        "client": ("127.0.0.1", 1),
        "headers": headers,
    }
    await app(scope, receive, send)
    return int(sent[0]["status"])


@pytest.mark.usefixtures("ipv6_loopback")
def test_app_hands_dual_stack_sockets_to_the_server() -> None:
    seen: dict[str, Any] = {}

    class _Mcp:
        def run(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            for sock in kwargs["sockets"] or []:
                sock.close()

    assert _START["run_mcp_server"](_Mcp(), "0.0.0.0", free_port(), "/p", {}) == 0
    assert seen["host"] == "0.0.0.0"
    # IPv6 is only ever bound behind the local-network guard (#2915).
    assert [m.cls.__name__ for m in seen["middleware"]] == ["IPv6LanGuard"]
    assert seen["uvicorn_config"]["proxy_headers"] is False
    families = {sock.family for sock in seen["sockets"]}
    assert families == {socket.AF_INET, socket.AF_INET6}


@pytest.mark.usefixtures("ipv6_loopback")
async def test_forged_ingress_address_cannot_skip_the_cloudflare_access_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Cloudflare Access guard reads the peer before the IPv6 guard applies
    the proxy headers, so X-Forwarded-For cannot claim to be ingress (#3256)."""
    _configure_cloudflare_access(monkeypatch)
    seen: dict[str, Any] = {}

    class _Mcp:
        def run(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            for sock in kwargs["sockets"] or []:
                sock.close()

    assert _START["run_mcp_server"](_Mcp(), "0.0.0.0", free_port(), "/p", {}) == 0
    names = [m.cls.__name__ for m in seen["middleware"]]
    assert names == ["CloudflareAccessGuard", "IPv6LanGuard"]
    assert seen["uvicorn_config"]["proxy_headers"] is False
    assert await _spoofed_ingress_status(seen["middleware"]) == 403


def test_app_with_a_specific_host_keeps_uvicorns_own_bind() -> None:
    # An MCP_HOST override binds exactly that host, unguarded, with uvicorn's
    # proxy-header handling intact for a reverse proxy in front of it.
    seen: dict[str, Any] = {}

    class _Mcp:
        def run(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    assert _START["run_mcp_server"](_Mcp(), "127.0.0.1", free_port(), "/p", {}) == 0
    assert seen["sockets"] is None
    assert "middleware" not in seen
    assert "proxy_headers" not in seen["uvicorn_config"]


async def test_forged_ingress_address_cannot_skip_the_check_behind_mcp_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With an MCP_HOST override, the proxy headers are applied after the
    Cloudflare Access guard has read the transport peer (#3256)."""
    _configure_cloudflare_access(monkeypatch)
    seen: dict[str, Any] = {}

    class _Mcp:
        def run(self, **kwargs: Any) -> None:
            seen.update(kwargs)

    assert _START["run_mcp_server"](_Mcp(), "127.0.0.1", free_port(), "/p", {}) == 0
    names = [m.cls.__name__ for m in seen["middleware"]]
    assert names == ["CloudflareAccessGuard", "ProxyHeadersMiddleware"]
    assert seen["uvicorn_config"]["proxy_headers"] is False
    assert await _spoofed_ingress_status(seen["middleware"]) == 403


@pytest.mark.usefixtures("ipv6_loopback")
def test_a_failed_family_releases_the_one_already_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _IPv6Refused(listen_sockets.ListenSocket):
        def bind(self, address: Any) -> None:
            if self.family == socket.AF_INET6:
                raise OSError(errno.EACCES, "Permission denied")
            super().bind(address)

    monkeypatch.setattr(listen_sockets, "ListenSocket", _IPv6Refused)
    port = free_port()
    with pytest.raises(OSError):
        listen_sockets.wildcard_listen_sockets("0.0.0.0", port)
    # The IPv4 socket bound before IPv6 failed must be closed again: a plain
    # bind on its loopback succeeds only then.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", port))


@pytest.mark.usefixtures("ipv6_loopback")
@pytest.mark.parametrize(
    "ipv6_listed_first", [False, True], ids=["ipv4-listed-first", "ipv6-listed-first"]
)
def test_port_held_on_ipv6_only_keeps_the_ipv4_listener(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    ipv6_listed_first: bool,
) -> None:
    # Before IPv6 was added the server bound IPv4 alone; another process
    # holding the port on IPv6 must not stop it from starting.
    getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: sorted(
            getaddrinfo(*args),
            key=lambda info: (info[0] == socket.AF_INET) == ipv6_listed_first,
        ),
    )
    with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as taken:
        taken.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
        taken.bind(("::", 0))
        taken.listen()
        port = taken.getsockname()[1]
        sockets = listen_sockets.wildcard_listen_sockets("0.0.0.0", port)
    assert sockets is not None
    try:
        assert [sock.family for sock in sockets] == [socket.AF_INET]
        # The family is set at creation; serving proves the socket really bound.
        sockets[0].listen()
        assert _connects("127.0.0.1", port)
        assert "already in use on IPv6" in caplog.text
    finally:
        for sock in sockets:
            sock.close()
