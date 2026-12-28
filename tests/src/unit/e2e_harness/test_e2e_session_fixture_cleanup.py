"""A failed testcontainer setup must not leave the staged config on disk.

The staged config is seeded from ``initial_test_state`` and, when
``GITHUB_TOKEN`` is set, that token is written into its Marketplace config
entry. A failure before the session fixture's ``yield`` (a staging step, an
unreachable base host, a readiness timeout, a boot error) skips its
post-``yield`` ``finally``, so the fixture creates the directory and registers
its removal as a request finalizer before staging starts; pytest runs
finalizers on setup failure too.

Each test runs the real fixture (``_e2e_session``): real staging, the real
container build, and readiness gates that ask the unit tests' real Home
Assistant. Only Docker is replaced.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import requests
from homeassistant.config_entries import (
    STORAGE_KEY,
    STORAGE_VERSION,
    STORAGE_VERSION_MINOR,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_bytes
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from requests_mock import ANY

from ha_mcp import config
from ha_mcp._vendor.websockets.asyncio.client import ClientConnection
from ha_mcp.client.exceptions import HomeAssistantCommandError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from tests.src.e2e import _conftest_haos, _conftest_knobs
from tests.src.e2e._conftest_haos import _prepare_haos_image

from .._core_client import refused_url
from ._e2e_session import (
    SessionRequest,
    plain_container_session,
    running_home_assistant,
)

# The E2E test module imports its shared constants from the tests directory.
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from tests.src.e2e.workflows.embedded.test_embedded_dependency_conflict import (
    _HEADERS,
    _enable_server_entry,
    _foreign_state,
    _wait_for_embedded,
)


def _assert_finalizer_removed(request: SessionRequest, staged: Path) -> None:
    assert staged.is_dir(), "precondition: the fixture created the staging directory"
    assert request.finalizers, "cleanup must be registered before staging starts"
    request.finalize()
    assert not staged.exists(), "the finalizer must remove the staged config"


def test_a_staging_failure_after_the_token_is_written_still_removes_it(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """The leaked directory is the one that matters: it holds an injected token.

    An invalid component source fails during staging after the token is written.
    """
    token = "ghp_staged_token_must_not_survive"
    # Staging fails before the container starts, so nothing connects to it.
    session = plain_container_session(
        monkeypatch, request, tmp_path, home_assistant_url="http://127.0.0.1:1"
    )
    monkeypatch.setenv("GITHUB_TOKEN", token)
    monkeypatch.setenv("E2E_BACKEND", "embedded")
    source = tmp_path / "missing-component"
    source.mkdir()
    monkeypatch.setenv("HA_MCP_TEST_COMPONENT", str(source))

    with pytest.raises(ValueError, match="missing-component"):
        next(session.fixture())

    staged = session.staged_dir()
    storage = staged / ".storage" / "core.config_entries"
    assert token in storage.read_text(), "precondition: the token was written"
    _assert_finalizer_removed(session.request, staged)


def test_a_readiness_failure_still_removes_the_staged_config(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    socket_enabled: None,
) -> None:
    session = plain_container_session(
        monkeypatch, request, tmp_path, home_assistant_url=refused_url()
    )
    monkeypatch.setenv(_conftest_knobs.READY_TIMEOUT_ENV_VAR, "1")

    with pytest.raises(pytest.fail.Exception, match="did not become ready"):
        next(session.fixture())

    _assert_finalizer_removed(session.request, session.staged_dir())


async def test_a_successful_session_removes_the_staged_config_after_the_container_stops(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    # A blank component override uses the checkout even from another directory.
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    monkeypatch.setenv("HA_MCP_TEST_COMPONENT", "")
    session = plain_container_session(
        monkeypatch,
        request,
        tmp_path,
        home_assistant_url=core_client.base_url,
        token=core_client.token,
    )
    generator = session.fixture()

    async with running_home_assistant(hass):
        info = await hass.async_add_executor_job(next, generator)
    staged = Path(info["config_path"])
    try:
        assert (staged / "custom_components/ha_mcp_tools/manifest.json").is_file()
        assert await hass.async_add_executor_job(staged.is_dir), (
            "the session needs its staged config while it runs"
        )
        assert session.request.finalizers, (
            "cleanup must be registered for a successful session too"
        )

        generator.close()

        assert await hass.async_add_executor_job(staged.is_dir), (
            "the finalizer runs after the container block releases the bind mount; "
            "removing the directory earlier would pull it out from under Home Assistant"
        )
    finally:
        # The helper's own SessionRequest: pytest never runs these finalizers.
        generator.close()
        await hass.async_add_executor_job(session.request.finalize)
    assert not await hass.async_add_executor_job(staged.exists), (
        "the finalizer must remove the staged config"
    )


async def test_the_fixture_points_every_client_at_the_resolved_host(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> None:
    """``HA_E2E_BASE_HOST`` names the host, and a client built before the
    session must not keep the previous Home Assistant's URL: the settings cache
    and a pooled, connected client both point at it until the fixture resets
    them."""
    session = plain_container_session(
        monkeypatch,
        request,
        tmp_path,
        home_assistant_url=core_client.base_url,
        token=core_client.token,
    )
    previous_url = core_client.base_url.replace("127.0.0.1", "localhost")
    monkeypatch.setenv("HOMEASSISTANT_URL", previous_url)
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", core_client.token)
    config.reset_global_settings()
    assert config.get_global_settings().homeassistant_url == previous_url
    previous = await websocket_manager.get_client(
        core_client.base_url, core_client.token, verify_ssl=False
    )
    pooled = websocket_manager.pooled_client(
        core_client.base_url, core_client.token, False
    )
    assert pooled is previous

    generator = session.fixture()
    try:
        async with running_home_assistant(hass):
            info = await hass.async_add_executor_job(next, generator)
        assert info["base_url"] == core_client.base_url
        assert os.environ["HOMEASSISTANT_URL"] == info["base_url"]
        assert config.get_global_settings().homeassistant_url == info["base_url"]
        # The next lookup must build a client of its own rather than reuse the
        # one pooled before the session.
        assert (
            websocket_manager.pooled_client(
                core_client.base_url, core_client.token, False
            )
            is None
        )
    finally:
        generator.close()
        await hass.async_add_executor_job(session.request.finalize)
        await previous.disconnect()


# -- the embedded conflict test's polling through transient timeouts ---------


@pytest.mark.parametrize("entry_exists", [True, False])
async def test_enabling_entry_closes_its_websocket(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    entry_exists: bool,
) -> None:
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    assert await async_setup_component(hass, "config", {})
    entry = MockConfigEntry(domain="light")
    if entry_exists:
        entry.add_to_hass(hass)
    connections: list[ClientConnection] = []
    connect = HomeAssistantWebSocketClient.connect

    async def record_connection(client: HomeAssistantWebSocketClient) -> bool:
        connected = await connect(client)
        if connected:
            assert client.websocket is not None
            connections.append(client.websocket)
        return connected

    monkeypatch.setattr(HomeAssistantWebSocketClient, "connect", record_connection)
    if entry_exists:
        await _enable_server_entry(
            core_client.base_url, core_client.token, entry.entry_id
        )
    else:
        with pytest.raises(HomeAssistantCommandError):
            await _enable_server_entry(
                core_client.base_url, core_client.token, entry.entry_id
            )
    (connection,) = connections
    assert connection.close_code is not None


async def test_transient_foreign_state_timeout_reaches_the_core_entity(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hass.states.async_set("sensor.foreign_dependency", "0.2.0")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost,::1")
    monkeypatch.setitem(_HEADERS, "Authorization", f"Bearer {core_client.token}")
    send = requests.adapters.HTTPAdapter.send
    attempts = []

    def stall_once(adapter, request, **kwargs):
        attempts.append(request.url)
        if len(attempts) == 1:
            raise requests.ReadTimeout("initial state read stalled")
        return send(adapter, request, **kwargs)

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", stall_once)
    state = await hass.async_add_executor_job(_foreign_state, core_client.base_url)

    assert state["state"] == "0.2.0"
    assert len(attempts) == 2


def test_transient_initialize_timeout_reaches_the_mcp_session(requests_mock) -> None:
    requests_mock.post(
        ANY,
        [
            {"exc": requests.ReadTimeout("initial handshake stalled")},
            {
                "json": {"jsonrpc": "2.0", "id": 1, "result": {}},
                "headers": {
                    "Content-Type": "application/json",
                    "Mcp-Session-Id": "ready",
                },
            },
            {"status_code": 202},
        ],
    )

    assert _wait_for_embedded("http://embedded.test") == "ready"


# -- pre-boot HAOS image refresh and its failures at the guestfish boundary --


@pytest.fixture
def guest_disk(tmp_path, monkeypatch):
    """Serve guestfish's filesystem operations on an unpacked guest data partition."""
    guest = tmp_path / "guest"
    home = guest / "supervisor/homeassistant"
    storage = home / ".storage"
    storage.mkdir(parents=True)
    entry = MockConfigEntry(
        domain="ha_mcp_tools",
        entry_id=_conftest_haos.HA_MCP_SERVER_ENTRY_ID,
        data={"entry_type": "server"},
    )
    (storage / STORAGE_KEY).write_bytes(
        json_bytes(
            {
                "key": STORAGE_KEY,
                "version": STORAGE_VERSION,
                "minor_version": STORAGE_VERSION_MINOR,
                "data": {"entries": [entry.as_storage_fragment]},
            }
        )
    )
    component = home / "custom_components/ha_mcp_tools"
    component.mkdir(parents=True)
    (component / "stale-wheel.whl").write_bytes(b"removed from this checkout")
    image = tmp_path / "worker.qcow2"
    image.touch()
    seed = tmp_path / "home-assistant_v2.db"
    seed.touch()
    monkeypatch.setattr(_conftest_haos, "session_recorder_seed", lambda: seed)
    monkeypatch.setenv("PYTEST_XDIST_WORKER", "master")
    for port in ("HA", "SSH", "ADDON", "SSH_DEBUG"):
        monkeypatch.setenv(f"HAOS_TEST_{port}_PORT", "0")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("E2E_NO_TOOLS_ENTRY", raising=False)
    failures: set[str] = set()

    def guestfish(command, **kwargs):
        assert command[0] == "guestfish"
        assert str(image) in command
        for index, op in enumerate(command):
            if op == "rm-rf":
                shutil.rmtree(guest / command[index + 1].lstrip("/"))
            elif op in ("copy-in", "copy-out"):
                source, destination = map(Path, command[index + 1 : index + 3])
                if (
                    op == "copy-in"
                    and source.name == "ha_mcp_tools"
                    and "disk-full" in failures
                ):
                    raise subprocess.CalledProcessError(
                        1, command, stderr="copy-in: No space left on device"
                    )
                if source.name == "core.config_entries" and op in failures:
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                if op == "copy-in":
                    destination = guest / destination.relative_to("/")
                else:
                    source = guest / source.relative_to("/")
                if source.is_dir():
                    shutil.copytree(source, destination / source.name)
                else:
                    shutil.copy2(source, destination)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", guestfish)
    return image, component, failures


def assert_component_refreshed(installed: Path) -> None:
    assert not (installed / "stale-wheel.whl").exists()
    checkout = Path(__file__).resolve().parents[4] / "custom_components/ha_mcp_tools"
    inventory = json.loads((checkout / "bundle/wheels.json").read_bytes())
    for file in ["wheels.json", "server.whl", "private-imports.zip", *inventory]:
        assert (installed / "bundle" / file).read_bytes() == (
            checkout / "bundle" / file
        ).read_bytes()


def test_reused_worker_image_replaces_stale_component(guest_disk):
    image, installed, _ = guest_disk
    _prepare_haos_image(image, inaddon=False, haos_embedded=False, haos_stdio=False)
    assert_component_refreshed(installed)


def test_external_boot_reports_credential_read_failure_to_smoke(guest_disk):
    image, installed, failures = guest_disk
    failures.add("copy-out")

    prepared, error = _prepare_haos_image(
        image, inaddon=False, haos_embedded=False, haos_stdio=False
    )

    assert prepared == image
    assert error and "timed out" in error
    assert_component_refreshed(installed)


def test_component_write_failure_names_image_and_guestfish_error(guest_disk):
    image, _, failures = guest_disk
    failures.add("disk-full")
    with pytest.raises(RuntimeError, match="No space left on device") as exc:
        _prepare_haos_image(image, inaddon=False, haos_embedded=False, haos_stdio=False)
    assert str(image) in str(exc.value)


@pytest.mark.parametrize(
    ("operation", "embedded"), [("copy-out", True), ("copy-in", False)]
)
def test_required_credential_or_uncertain_write_aborts_boot(
    guest_disk, operation, embedded
):
    image, _, failures = guest_disk
    failures.add(operation)

    with pytest.raises(subprocess.TimeoutExpired):
        _prepare_haos_image(
            image, inaddon=False, haos_embedded=embedded, haos_stdio=False
        )
