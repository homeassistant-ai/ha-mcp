"""Start the bundled server and exercise its webhook and LLM API inside Core."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest
import requests
from test_constants import HA_TEST_IMAGE, TEST_TOKEN

from ha_mcp.hacs_auto_refresh import MARKER_FILENAME_PREFIX

from ...utilities.streamable_http import parse_mcp_response
from ...utilities.wait_helpers import wait_for_condition

# ``not_on_embedded``: this test boots its OWN dedicated in-process MCP server container to
# prove the install method end to end. The embedded backend (E2E_BACKEND=embedded)
# already exercises that exact path as its session backend for every test in the
# suite, so running this here would redundantly repeat a full container boot.
# It keeps running on the plain container lane (where the session server
# is in-process, not the embedded integration), which is its real home.
pytestmark = [
    pytest.mark.slow,
    pytest.mark.container_only,
    pytest.mark.not_on_embedded,
]

_DOMAIN = "ha_mcp_tools"
# unique_id of the single-instance server entry (config_flow's _SERVER_UNIQUE_ID).
_UNIQUE_ID = "ha_mcp_tools-server"
_ENTRY_ID = "e2e_test_ha_mcp_server_entry"
# Stable, known secrets seeded into entry.data so the test knows the webhook URL
# up front (otherwise async_setup_entry would generate them and the test could
# not address the endpoint without reading them back out of .storage).
_WEBHOOK_ID = "mcp_e2e_ha_mcp_server_0123456789abcdef"
_SECRET_PATH = "/private_e2e_ha_mcp_server_secret"
_SERVER_PORT = 9584
# Where the in-process server keeps its data dir: the component points
# HA_MCP_CONFIG_DIR at ``hass.config.path(SERVER_CONFIG_SUBDIR)``, so it lands
# under the bind-mounted /config and is readable from the host. Duplicated from
# custom_components/ha_mcp_tools/const.py (SERVER_CONFIG_SUBDIR), same as
# _conftest_embedded's _EMBEDDED_SERVER_CONFIG_SUBDIR.
_SERVER_CONFIG_SUBDIR = ".ha_mcp"

# Wait for the bundled server and its webhook to become ready.
_READY_TIMEOUT_S = 600
_READY_POLL_S = 5

_REPO_ROOT = Path(__file__).resolve().parents[5]
_INITIAL_STATE = _REPO_ROOT / "tests" / "initial_test_state"
_INTEGRATION_SRC = _REPO_ROOT / "custom_components" / "ha_mcp_tools"


def _docker_available() -> bool:
    try:
        import docker as docker_sdk

        docker_sdk.from_env().ping()
        return True
    except Exception:  # noqa: BLE001
        return False


def _seed_config(config_path: Path, *, server_disabled: bool = False) -> None:
    """Install the integration + seed a config entry into a fresh config dir."""
    shutil.copytree(_INITIAL_STATE, config_path, dirs_exist_ok=True)

    dest = config_path / "custom_components" / _DOMAIN
    dest.mkdir(parents=True, exist_ok=True)
    component = os.environ.get("HA_MCP_TEST_COMPONENT") or _INTEGRATION_SRC
    shutil.copytree(component, dest, dirs_exist_ok=True)

    storage_file = config_path / ".storage" / "core.config_entries"
    data = json.loads(storage_file.read_text())
    entries = data.setdefault("data", {}).setdefault("entries", [])
    entries.append(
        {
            "created_at": "2025-09-07T23:56:28.040744+00:00",
            "data": {
                "entry_type": "server",
                "webhook_id": _WEBHOOK_ID,
                "secret_path": _SECRET_PATH,
                # The component no longer provisions an administrator (#2427).
                "admin_token": TEST_TOKEN,
            },
            "disabled_by": "user" if server_disabled else None,
            "discovery_keys": {},
            "domain": _DOMAIN,
            "entry_id": _ENTRY_ID,
            "minor_version": 2,
            "modified_at": "2025-09-07T23:56:28.040747+00:00",
            "options": {
                "server_port": _SERVER_PORT,
                "bind_host": "127.0.0.1",
                "webhook_auth": "none",
            },
            "pref_disable_new_entities": False,
            "pref_disable_polling": False,
            "source": "import",
            "subentries": [],
            "title": "HA-MCP Server",
            "unique_id": _UNIQUE_ID,
            "version": 1,
        }
    )
    storage_file.write_text(json.dumps(data, indent=2))

    # The seeded configuration.yaml already raises custom_components.ha_mcp_tools
    # to INFO (tests/initial_test_state/configuration.yaml), so the component's
    # success lines reach home-assistant.log here without a second logger: block.

    # HA runs as uid 0 in the test image but the bind mount must be traversable.
    for path in config_path.rglob("*"):
        try:
            path.chmod(0o777 if path.is_dir() else 0o666)
        except OSError:
            pass  # Best-effort chmod; some testcontainer mounts refuse it.


def _wait_http_ok(url: str, headers: dict[str, str], timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if requests.get(url, headers=headers, timeout=5).status_code == 200:
                return
        except requests.exceptions.RequestException:
            pass  # HA still booting; retry until the deadline.
        time.sleep(2)
    raise AssertionError(f"{url} not ready within {timeout}s")


def _mcp_post(
    base_url: str,
    payload: dict[str, Any],
    *,
    session_id: str | None = None,
) -> requests.Response:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return requests.post(
        f"{base_url}/api/webhook/{_WEBHOOK_ID}",
        headers=headers,
        data=json.dumps(payload),
        timeout=60,
    )


def _parse_mcp(resp: requests.Response) -> dict[str, Any] | None:
    """Parse a Streamable-HTTP MCP response (JSON body or SSE) to a JSON-RPC dict."""
    return parse_mcp_response(resp.headers.get("Content-Type", ""), resp.content)


def _initialize(base_url: str) -> tuple[bool, str | None]:
    """Run the MCP initialize handshake.

    Returns ``(ok, session_id)`` — ``ok`` is True when the server returned a valid
    JSON-RPC result; ``session_id`` is the ``Mcp-Session-Id`` header if the server
    issued one (stateless mode may not).
    """
    resp = _mcp_post(
        base_url,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "ha_mcp_server-e2e", "version": "1.0"},
            },
        },
    )
    parsed = _parse_mcp(resp)
    if not parsed or "result" not in parsed:
        return False, None
    session_id = resp.headers.get("Mcp-Session-Id")
    if session_id:
        # Best-effort: some servers require the initialized notification before
        # accepting further requests.
        _mcp_post(
            base_url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session_id=session_id,
        )
    return True, session_id


@pytest.fixture(scope="module")
def embedded_ha():
    """Boot a dedicated HA container running the in-process MCP server entry.

    Yields ``(base_url, session_id, config_path, container)`` once the in-process
    MCP server has started and registered its ingress webhook.
    ``config_path`` is the bind-mounted /config dir — the LLM-API test reads
    ``home-assistant.log`` from it to prove the registration ran inside HA.
    """
    if not _docker_available():
        pytest.skip("Docker is not available for the embedded-server e2e")

    from testcontainers.core.container import DockerContainer

    config_path = Path(tempfile.mkdtemp(prefix="ha_mcp_server_e2e_"))
    _seed_config(config_path)

    container = (
        DockerContainer(HA_TEST_IMAGE)
        .with_exposed_ports(8123)
        .with_volume_mapping(str(config_path), "/config", "rw")
        .with_env("TZ", "UTC")
    )
    container.start()
    try:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(8123)
        base_url = f"http://{host}:{port}"
        headers = {"Authorization": f"Bearer {TEST_TOKEN}"}

        _wait_http_ok(f"{base_url}/api/", headers, timeout=120)

        # Poll until the bring-up (loading the bundled server, then server
        # start + webhook registration) completes and MCP initialize returns a
        # valid JSON-RPC result.
        deadline = time.monotonic() + _READY_TIMEOUT_S
        session_id: str | None = None
        ready = False
        while time.monotonic() < deadline:
            try:
                ready, session_id = _initialize(base_url)
            except requests.exceptions.RequestException:
                ready = False
            if ready:
                break
            time.sleep(_READY_POLL_S)
        if not ready:
            logs = container.get_logs()
            raise AssertionError(
                "in-process MCP server did not become reachable via its webhook within "
                f"{_READY_TIMEOUT_S}s. Container logs:\n{logs}"
            )
        yield base_url, session_id, config_path, container
    finally:
        with contextlib.suppress(Exception):
            container.stop()


class TestEmbeddedServerEndToEnd:
    def test_initialize_and_list_tools(self, embedded_ha):
        base_url, session_id, _config, _container = embedded_ha
        resp = _mcp_post(
            base_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session_id=session_id,
        )
        parsed = _parse_mcp(resp)
        assert parsed is not None, f"unparseable tools/list response: {resp.text[:500]}"
        assert "result" in parsed, parsed
        tools = parsed["result"].get("tools", [])
        names = {t.get("name") for t in tools}
        # The full ha-mcp inventory is present (well above the selection-accuracy
        # threshold); a handful would mean a truncated / wrong server.
        assert len(tools) > 60, f"expected the full tool inventory, got {len(tools)}"
        assert "ha_get_state" in names

    def test_read_only_tool_call(self, embedded_ha):
        base_url, session_id, _config, _container = embedded_ha
        resp = _mcp_post(
            base_url,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "ha_get_state",
                    "arguments": {"entity_id": "sun.sun"},
                },
            },
            session_id=session_id,
        )
        parsed = _parse_mcp(resp)
        assert parsed is not None, f"unparseable tools/call response: {resp.text[:500]}"
        assert "result" in parsed, parsed
        # The tool ran against the real HA instance and returned content.
        assert parsed["result"].get("content"), parsed

    def test_llm_api_registered_inside_ha(self, embedded_ha):
        """The bring-up registered the toolset as an LLM API in the REAL HA.

        The unit tier fakes ``homeassistant.helpers.llm``; this asserts the
        real ``llm.async_register_api`` call succeeded inside a real Home
        Assistant core — via the INFO line ``async_register_llm_api`` logs on
        success (llm_api.py notes this test asserts on that message). The
        webhook becoming reachable races the registration by a few seconds
        (registration runs right after webhook bring-up and imports the mcp
        SDK on the executor first), so the log is polled briefly.
        """
        _base_url, _session_id, config_path, _container = embedded_ha
        log_file = config_path / "home-assistant.log"
        needle = "Registered the HA-MCP toolset as LLM API"
        deadline = time.monotonic() + 60
        log_text = ""
        while time.monotonic() < deadline:
            if log_file.exists():
                log_text = log_file.read_text(encoding="utf-8", errors="replace")
                if needle in log_text:
                    return
            time.sleep(2)
        assert needle in log_text, (
            "LLM API registration line not found in home-assistant.log; "
            f"tail:\n{log_text[-3000:]}"
        )

    async def test_llm_api_client_path_full_catalog(self, embedded_ha):
        """Drive the LLM API's real client stack against the real server.

        ``llm_api.py`` cannot be imported here (its module-level
        ``homeassistant.*`` imports need a running HA), so this makes the
        same call sequence it makes, with the real SDK, against the real
        server: streamable-HTTP session -> ``initialize`` (whose
        ``instructions`` become the API prompt) -> ``tools/list`` -> one
        read-only ``call_tool`` dumped the way ``HaMcpTool.async_call``
        returns it, plus the per-tool exposure stamps the component filters
        on. The transport is NOT the same: this drives the webhook relay URL
        and lets the SDK build its own default httpx client, whereas
        ``mcp_session`` targets the loopback URL with a dedicated client
        (explicit generous timeout, ``verify=False``, ``trust_env=False``).

        Schema conversion is deliberately NOT asserted here. Converting in
        this process runs the TEST HOST's library, which since Core 2026.9 is
        not even the one Home Assistant resolves (``probatio.from_openapi``),
        and it never performs the re-emission Core applies before a
        conversation turn — so a green run here says nothing about whether
        the toolset converts inside HA. ``test_llm_api_in_ha.py`` runs the
        component's own conversion path in Home Assistant's own interpreter
        and owns that proof (#2361).
        """
        # The SHARED SDK, as llm_api.py uses — not ha-mcp's vendored copy.
        from mcp.client.session import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        base_url, _session_id, _config, _container = embedded_ha
        url = f"{base_url}/api/webhook/{_WEBHOOK_ID}"

        async with asyncio.timeout(120):
            async with (
                streamable_http_client(url=url) as (read_stream, write_stream, _),
                ClientSession(read_stream, write_stream) as session,
            ):
                init = await session.initialize()
                # The server ships real instructions; the LLM API uses them
                # as the api_prompt (fallback prompt should stay dead code).
                assert init.instructions and len(init.instructions) > 50

                listed = await session.list_tools()
                assert len(listed.tools) > 60, (
                    f"expected the full tool inventory, got {len(listed.tools)}"
                )

                call = await session.call_tool("ha_get_state", {"entity_id": "sun.sun"})
                dumped = call.model_dump(exclude_unset=True, exclude_none=True)
                assert dumped.get("content"), dumped
                assert not dumped.get("isError"), dumped

                # LLM-API exposure stamp (#1745): the REAL server must stamp
                # every tool with _meta.ha_mcp so the component's filtering
                # has its data. Deny-by-default set spot-checked both ways —
                # ha_restart is on the raw MCP surface (this listing) but
                # marked hidden from conversation agents, which is the whole
                # no-cross-talk design.
                stamps = {}
                unstamped = []
                for tool in listed.tools:
                    meta = (tool.meta or {}).get("ha_mcp") or {}
                    if not isinstance(meta.get("llm_api_exposed"), bool):
                        unstamped.append(tool.name)
                    else:
                        stamps[tool.name] = meta
                assert not unstamped, (
                    f"tools missing the LLM-API exposure stamp: {unstamped}"
                )
                assert stamps["ha_restart"]["llm_api_exposed"] is False
                assert stamps["ha_reload_core"]["llm_api_exposed"] is False
                assert stamps["ha_manage_backup"]["llm_api_exposed"] is False
                assert stamps["ha_get_state"]["llm_api_exposed"] is True
                assert stamps["ha_search"]["llm_api_exposed"] is True
                # Pinned state rides the same stamp (mirrored directly in the
                # component's tool-search mode).
                assert stamps["ha_search"]["pinned"] is True
                assert stamps["ha_get_state"]["pinned"] is False

    async def test_embedded_server_leaves_the_nudge_off_by_default(self, embedded_ha):
        """The in-process server runs the store startup nudge only when opted in.

        ``hacs_refresh_lifespan`` is attached to the server itself, so the
        in-process server schedules it (``embedded_server`` enters
        ``mcp._lifespan_manager()`` around uvicorn). The nudge is opt-in, and an
        embedded install never ran it before, so it has no marker and nothing
        turns it on for it. The opted-in launcher lanes live in
        tests/src/e2e/workflows/hacs/test_auto_refresh_startup.py.

        Readiness is the ``embedded_ha`` fixture itself — it only yields once
        MCP ``initialize`` succeeded, which is past server start and so past
        the lifespan.

        NOTE (skip-ceiling coupling): this module is ``container_only`` +
        ``not_on_embedded``, so
        adding a test here bumps the haos, haos_inaddon, haos_embedded and
        embedded ceilings in
        tests/src/e2e/basic/test_backend_dispatch_smoke.py by one.
        """
        _base_url, _session_id, config_path, _container = embedded_ha
        data_dir = config_path / _SERVER_CONFIG_SUBDIR

        # The component creates this dir during bring-up; the test seeds
        # nothing into it. Its absence would mean the glob below is pointed at
        # the wrong path, which would make "no marker" prove nothing.
        assert data_dir.is_dir(), (
            f"{data_dir} does not exist, so the in-process server's data dir "
            "is not where this test looks — check SERVER_CONFIG_SUBDIR in "
            "custom_components/ha_mcp_tools/const.py. /config contents: "
            f"{sorted(p.name for p in config_path.iterdir())}"
        )

        def marker_files() -> list[Path]:
            return list(data_dir.glob(f"{MARKER_FILENAME_PREFIX}_*.json"))

        # 10 s: the container ships a loaded store, so a nudge running without
        # the opt-in completes its pass (and writes the marker) on the first
        # attempt — this window covers the completion, not the retry schedule.
        appeared = await wait_for_condition(
            marker_files,
            timeout=10,
            condition_name=(
                "(not expected) store refresh marker in the in-process server's data dir"
            ),
        )
        assert not appeared, (
            "The in-process server wrote a store refresh marker "
            f"({[p.name for p in marker_files()]}) without opting in to the "
            "nudge (HAMCP_HACS_REFRESH_AFTER_UPDATE)."
        )
