"""The in-process server's "Local network" listener serves IPv6 too (issue #2915).

The worker tests start the server through ``EmbeddedServerManager.async_start``
on a real ``hass`` with a real server config entry and an administrator's
token. The listener uses real sockets with a controllable uvicorn server.
"""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import sys
import time
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import embedded_listen
from custom_components.ha_mcp_tools import embedded_server as es
from custom_components.ha_mcp_tools.const import (
    BIND_HOST_ALL,
    BIND_HOST_LOOPBACK,
    DATA_ADMIN_TOKEN,
    OPT_BIND_HOST,
    OPT_SERVER_PORT,
)

from .._core_client import free_port
from .._embedded_server_core import PRIVATE_SERVER, issue_admin_token
from .._embedded_server_core import embedded_server_env as embedded_server_env
from .._server_entry import add_server_entry

# These tests run their own listener on the loopback interface; Core's test
# plugin blocks sockets unless a test asks for them, as its own HTTP clients do.
pytestmark = [pytest.mark.usefixtures("socket_enabled"), pytest.mark.loop_debug]


def _require_ipv6_loopback() -> None:
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as sock:
            sock.bind(("::1", 0))
    except OSError:
        pytest.skip("IPv6 loopback unavailable")


def test_loopback_choice_is_unchanged() -> None:
    listener = embedded_listen.DirectListener(BIND_HOST_LOOPBACK, free_port())
    app = object()
    assert listener.wrap(app) == (app, True)
    assert listener.bind() == {}


@pytest.mark.usefixtures("embedded_server_env")
async def test_local_network_requires_its_bundled_dual_stack_helper(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    options = {OPT_BIND_HOST: BIND_HOST_ALL, OPT_SERVER_PORT: free_port()}
    manager, _ = await _worker(hass, monkeypatch, options)
    monkeypatch.setitem(sys.modules, f"{PRIVATE_SERVER}.listen_sockets", None)
    try:
        with pytest.raises(es.EmbeddedServerError, match="listen_sockets") as error:
            await manager.async_start()
        assert error.value.kind == "package"
    finally:
        await manager.async_stop()


async def _answer_http(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter
) -> None:
    await reader.readline()
    writer.write(b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
    await writer.drain()
    writer.close()


class _Uvicorn:
    """Stub uvicorn recording what the worker serves.

    ``serve`` listens on the sockets it is handed, as uvicorn does, reports
    itself started when ``starts`` is set, answers each request unless
    ``answers`` is off (#3335), and runs until told to exit.
    """

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, starts: bool, answers: bool = True
    ) -> None:
        self.app: Any = None
        self.config: dict[str, Any] = {}
        self.served: list[socket.socket] = []
        self.starts = starts
        self.answers = answers
        self.server = SimpleNamespace(
            should_exit=False, started=False, serve=self.serve
        )
        from custom_components.ha_mcp_tools.bundled_server import bundled_module

        uvicorn = bundled_module("uvicorn")

        monkeypatch.setattr(uvicorn, "Config", self.make_config)
        monkeypatch.setattr(uvicorn, "Server", lambda config: self.server)

    def make_config(self, app: Any, **config: Any) -> SimpleNamespace:
        self.app = app
        self.config = config
        return SimpleNamespace()

    async def _connection(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if self.answers:
            await _answer_http(reader, writer)
        else:
            await reader.readline()
            writer.close()

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        servers = []
        for sock in sockets or []:
            sock.listen()
            self.served.append(sock)
            servers.append(await asyncio.start_server(self._connection, sock=sock))
        self.server.started = self.starts
        # uvicorn's own main loop polls should_exit the same way.
        while not self.server.should_exit:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        for server in servers:
            server.close()


async def _worker(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    options: dict[str, Any],
    *,
    starts: bool = True,
    answers: bool = True,
) -> tuple[es.EmbeddedServerManager, _Uvicorn]:
    """Start the bundled server with a controllable uvicorn listener."""
    from custom_components.ha_mcp_tools.bundled_server import prepare_server

    await hass.async_add_executor_job(prepare_server)
    uvicorn = _Uvicorn(monkeypatch, starts=starts, answers=answers)
    data = {DATA_ADMIN_TOKEN: await issue_admin_token(hass)}
    entry = add_server_entry(hass, data=data, options=options)
    return es.EmbeddedServerManager(hass, entry), uvicorn


@pytest.mark.usefixtures("embedded_server_env")
async def test_worker_serves_guarded_dual_stack_and_releases_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_ipv6_loopback()
    options = {OPT_BIND_HOST: BIND_HOST_ALL, OPT_SERVER_PORT: free_port()}
    manager, uvicorn = await _worker(hass, monkeypatch, options)

    await manager.async_start()  # raises if the worker failed
    await manager.async_stop()

    assert type(uvicorn.app).__name__ == "IPv6LanGuard"
    assert uvicorn.config["proxy_headers"] is False
    assert {sock.family for sock in uvicorn.served} == {socket.AF_INET, socket.AF_INET6}
    assert all(sock.fileno() == -1 for sock in uvicorn.served)


@pytest.mark.usefixtures("embedded_server_env")
async def test_busy_port_reads_as_a_startup_exit(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _require_ipv6_loopback()
    resolve = socket.getaddrinfo

    def resolve_test_listener(host, port, *args, **kwargs):
        return resolve("127.0.0.1" if host is None else host, port, *args, **kwargs)

    # Both sockets must contend for exactly the same address, including on WSL.
    monkeypatch.setattr(socket, "getaddrinfo", resolve_test_listener)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        options = {
            OPT_BIND_HOST: BIND_HOST_ALL,
            OPT_SERVER_PORT: taken.getsockname()[1],
        }
        manager, uvicorn = await _worker(hass, monkeypatch, options)
        with pytest.raises(es.EmbeddedServerError) as exc:
            await manager.async_start()
        await manager.async_stop()
    message = str(exc.value)
    assert "exited during startup" in message
    assert os.strerror(errno.EADDRINUSE) in message
    assert uvicorn.served == []  # never served on the busy port


@pytest.mark.usefixtures("embedded_server_env")
async def test_readiness_ignores_another_process_on_the_port(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another listener on the port answered the loopback probe, so a server
    # that never started was reported as running.
    monkeypatch.setattr(es, "READY_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(es, "READY_STALL_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(es, "READY_TOTAL_CAP_SECONDS", 10.0)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
        other.bind(("127.0.0.1", 0))
        other.listen()
        answering = await asyncio.start_server(_answer_http, sock=other)
        options = {
            OPT_BIND_HOST: BIND_HOST_LOOPBACK,
            OPT_SERVER_PORT: other.getsockname()[1],
        }

        never_started, _ = await _worker(hass, monkeypatch, options, starts=False)
        with pytest.raises(es.EmbeddedServerError, match="did not become reachable"):
            await never_started.async_start()
        assert never_started.is_running is False

        started, _ = await _worker(hass, monkeypatch, options, starts=True)
        await started.async_start()  # its own server started, and the port answers
        assert started.is_running is True
        await started.async_stop()
        answering.close()


@pytest.mark.usefixtures("embedded_server_env")
@pytest.mark.parametrize("process_info", [True, False], indirect=True)
async def test_a_server_that_answers_no_request_asks_for_a_restart(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, process_info: None
) -> None:
    """#3335: started and accepting connections, but every request dropped
    because a package was replaced under the loaded server. The TCP probe
    alone reported it running."""
    monkeypatch.setattr(es, "READY_POLL_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(embedded_listen, "PROBE_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(embedded_listen, "UNANSWERED_SECONDS", 0.5)
    _require_ipv6_loopback()  # the dual-stack bind hands the stub its sockets
    options = {OPT_BIND_HOST: BIND_HOST_ALL, OPT_SERVER_PORT: free_port()}
    manager, _ = await _worker(hass, monkeypatch, options, answers=False)

    with pytest.raises(es.EmbeddedServerError, match="answers no request") as exc:
        await manager.async_start()

    assert exc.value.kind == "restart"
    # Nothing changed on disk here, so no package is blamed.
    assert "Loaded packages changed" not in str(exc.value)
    assert manager.is_running is False


async def test_a_response_that_arrives_in_pieces_counts_as_an_answer() -> None:
    async def split(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()
        writer.write(b"HT")
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.write(b"TP/1.1 404 Not Found\r\ncontent-length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(split, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await embedded_listen.async_probe_loopback(port, 2.0) is True
    finally:
        server.close()


@pytest.fixture
def process_info(
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> None:
    # Unit runners use their native psutil. The official-image E2E loads the wheel.
    import psutil

    from custom_components.ha_mcp_tools import bundled_server

    resolve = bundled_server.bundled_module

    # Home Assistant installs integration requirements while the suite runs, and
    # those would count as changed after this process started. Read the start
    # through psutil, but never earlier than now.
    now = time.time()
    started = SimpleNamespace(
        Process=lambda: SimpleNamespace(
            create_time=lambda: max(psutil.Process().create_time(), now)
        )
    )

    def native_dependency(name: str):
        if name == "psutil" and not getattr(request, "param", True):
            raise ImportError("missing psutil native extension")
        return started if name == "psutil" else resolve(name)

    monkeypatch.setattr(bundled_server, "bundled_module", native_dependency)


CHANGED = "Loaded packages changed since Home Assistant started:"


def _process_started_at_epoch(monkeypatch: pytest.MonkeyPatch, *, loads: bool) -> None:
    """Every installed package then looks replaced after Home Assistant started."""
    from custom_components.ha_mcp_tools import bundled_server

    resolve = bundled_server.bundled_module
    psutil = SimpleNamespace(Process=lambda: SimpleNamespace(create_time=lambda: 0.0))

    def module(name: str) -> Any:
        if name != "psutil":
            return resolve(name)
        if not loads:
            raise ImportError("missing psutil native extension")
        return psutil

    monkeypatch.setattr(bundled_server, "bundled_module", module)


@pytest.mark.parametrize("loads", [True, False])
def test_the_restart_message_lists_changed_packages_only_when_psutil_loads(
    monkeypatch: pytest.MonkeyPatch, loads: bool
) -> None:
    _process_started_at_epoch(monkeypatch, loads=loads)

    message = embedded_listen.unanswered_failure(9584)

    assert "Restart Home Assistant" in message
    assert (CHANGED in message) is loads


def test_a_package_gone_mid_scan_keeps_the_other_changed_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _process_started_at_epoch(monkeypatch, loads=True)
    real = embedded_listen.importlib.metadata.distribution

    def distribution(name: str) -> Any:
        if name == "pytest":
            raise embedded_listen.importlib.metadata.PackageNotFoundError(name)
        return real(name)

    monkeypatch.setattr(
        embedded_listen.importlib.metadata, "distribution", distribution
    )

    listed = embedded_listen.unanswered_failure(9584).partition(CHANGED)[2]
    assert listed.strip()
    assert "pytest " not in listed
