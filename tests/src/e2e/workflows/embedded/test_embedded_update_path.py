"""Exercise the released component and its update to the bundled checkout on real Core."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any
from uuid import uuid4
from zipfile import ZipFile

import pytest
import requests
from test_constants import HA_TEST_IMAGE, TEST_TOKEN

from ...utilities.streamable_http import parse_mcp_response

_UPDATE_PATH_ENV = "E2E_UPDATE_PATH"

# The released version may need to install dependencies during setup.
_PHASE1_READY_TIMEOUT_S = 600
# Restart Core with the component from the checkout.
_PHASE2_READY_TIMEOUT_S = 300
_READY_POLL_S = 5
_API_READY_TIMEOUT_S = 120

pytestmark = [
    pytest.mark.slow,
    pytest.mark.update_path,
    pytest.mark.skipif(
        os.environ.get(_UPDATE_PATH_ENV) != "1",
        reason=(
            "update-path e2e is a dedicated, expensive lane; set "
            f"{_UPDATE_PATH_ENV}=1 (its CI job does, with -m update_path) to run it"
        ),
    ),
    pytest.mark.timeout(_PHASE2_READY_TIMEOUT_S + 300),
]

_DOMAIN = "ha_mcp_tools"
# unique_id of the single-instance server entry (config_flow's _SERVER_UNIQUE_ID).
_UNIQUE_ID = "ha_mcp_tools-server"
_ENTRY_ID = "e2e_update_path_server_entry"
# Stable webhook id + secret seeded into entry.data so the test knows the connect
# URL up front (async_setup_entry would otherwise generate them into .storage).
_WEBHOOK_ID = "mcp_e2e_update_path_0123456789abcdef"
_SECRET_PATH = "/private_e2e_update_path_secret"
_SERVER_PORT = 9584

# Options-flow keys, mirrored as LITERALS from the released component's
# config_flow options schema (const.OPT_* values). They are hardcoded rather
# than imported because the component is a custom_component copied into the
# container, not a package importable from this test process — and pinning the
# literal wire keys means a rename in the component surfaces here as a failure
# (a breaking options-flow change) instead of being silently followed.
_OPT_SERVER_PORT = "server_port"
_OPT_BIND_HOST = "bind_host"
_OPT_WEBHOOK_AUTH = "webhook_auth"

_REPO_ROOT = Path(__file__).resolve().parents[5]
_INITIAL_STATE = _REPO_ROOT / "tests" / "initial_test_state"
_STABLE_TAG = "stable"
_RELEASES = "https://github.com/homeassistant-ai/ha-mcp/releases/download"


def _docker_probe_error() -> str | None:
    """Return None when the Docker daemon answers a ping, else the failure text.

    The module-level ``skipif`` guarantees this lane only runs with
    ``E2E_UPDATE_PATH=1`` — the dedicated CI job — and that lane REQUIRES Docker,
    so a probe failure is a hard error, not a skip. The exception text is
    captured and returned (the previous bare-except discarded WHY) so the
    fixture's ``pytest.fail`` is actionable.
    """
    try:
        import docker as docker_sdk

        docker_sdk.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"
    return None


def _released_zip_url() -> str | None:
    """The ``stable`` release's ZIP asset, or None for a release from before the ZIP."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(_REPO_ROOT), *args],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout

    manifest = json.loads(git("show", f"{_STABLE_TAG}:hacs.json"))
    if not manifest.get("zip_release"):
        return None
    versions = git("tag", "--points-at", f"{_STABLE_TAG}^{{}}", "--list", "v*").split()
    if len(versions) != 1:
        pytest.fail(f"{_STABLE_TAG!r} names no single release tag: {versions}")
    return f"{_RELEASES}/{versions[0]}/{manifest['filename']}"


def _export_released_component(dest_dir: Path) -> Path:
    """Extract the ``ha_mcp_tools`` component at the ``stable`` tag into ``dest_dir``.

    Uses ``git archive`` piped through Python's ``tarfile`` (no ``tar`` binary
    required, portable across CI runners), so the component under test is the
    RELEASED code a production user actually runs — not the working tree. Fails
    loudly if the ``stable`` tag is missing (the CI job checks out with
    fetch-depth 0 so it is present).
    """
    dest_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "git",
            "-C",
            str(_REPO_ROOT),
            "archive",
            "--format=tar",
            _STABLE_TAG,
            "--",
            f"custom_components/{_DOMAIN}",
        ],
        check=False,
        capture_output=True,
        timeout=120,
    )
    if result.returncode != 0:
        stderr = result.stderr.decode("utf-8", "replace").strip()
        pytest.fail(
            f"could not `git archive` the {_STABLE_TAG!r} tag — is it fetched? "
            f"(the CI job needs fetch-depth 0):\n{stderr}"
        )
    with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:") as tar:
        # filter="data" rejects absolute/traversing member paths (safe extract).
        tar.extractall(dest_dir, filter="data")
    component = dest_dir / "custom_components" / _DOMAIN
    if asset := _released_zip_url():
        # A release that ships its bundle in a ZIP is what the Marketplace
        # installs; the tag's tree holds neither the wheels nor the server.
        shutil.rmtree(component)
        reply = requests.get(asset, timeout=300)
        reply.raise_for_status()
        with ZipFile(io.BytesIO(reply.content)) as archive:
            archive.extractall(component)
    if not component.is_dir():
        pytest.fail(
            f"the {_STABLE_TAG!r} archive did not contain custom_components/{_DOMAIN}"
        )
    return component


def _seed_config(config_path: Path, component_src: Path) -> None:
    """Install the RELEASED component and seed its server entry."""
    shutil.copytree(_INITIAL_STATE, config_path, dirs_exist_ok=True)

    dest = config_path / "custom_components" / _DOMAIN
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(component_src, dest, dirs_exist_ok=True)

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
                "admin_token": TEST_TOKEN,
            },
            "disabled_by": None,
            "discovery_keys": {},
            "domain": _DOMAIN,
            "entry_id": _ENTRY_ID,
            "minor_version": 2,
            "modified_at": "2025-09-07T23:56:28.040747+00:00",
            "options": {
                _OPT_SERVER_PORT: _SERVER_PORT,
                _OPT_BIND_HOST: "127.0.0.1",
                _OPT_WEBHOOK_AUTH: "none",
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


def _server_version(base_url: str) -> tuple[str | None, str | None]:
    """Run an MCP ``initialize`` and return ``(serverInfo.version, session_id)``.

    ``version`` is None when the server has not answered with a valid JSON-RPC
    result yet (still starting or restarting).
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
                "clientInfo": {"name": "ha_mcp_update_path-e2e", "version": "1.0"},
            },
        },
    )
    parsed = parse_mcp_response(resp.headers.get("Content-Type", ""), resp.content)
    if not parsed or "result" not in parsed:
        return None, None
    version = (parsed["result"].get("serverInfo") or {}).get("version")
    session_id = resp.headers.get("Mcp-Session-Id")
    if session_id:
        # Some servers want the initialized notification before further requests.
        _mcp_post(
            base_url,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            session_id=session_id,
        )
    return version, session_id


def _wait_for_server(
    base_url: str, timeout: int, *, expected_version: str | None = None
) -> tuple[str | None, str | None]:
    """Poll ``initialize`` until the server answers.

    When ``expected_version`` is given, keep polling until the server reports
    exactly that version (the reload window can briefly still serve the old
    build). Returns ``(version, session_id)`` on success, or ``(last_seen, None)``
    on timeout so the caller can fail with the version it actually saw.
    """
    deadline = time.monotonic() + timeout
    last_seen: str | None = None
    while time.monotonic() < deadline:
        try:
            version, session_id = _server_version(base_url)
        except requests.exceptions.RequestException:
            version, session_id = None, None
        if version is not None:
            last_seen = version
            if expected_version is None or version == expected_version:
                return version, session_id
        time.sleep(_READY_POLL_S)
    return last_seen, None


def _dump_logs(container: Any) -> Any:
    """Return the container's logs for an assertion message; never raises.

    Mirrors the ``contextlib.suppress`` get_logs pattern used at the phase-2
    failure so any error path can embed container logs without a secondary
    exception masking the original assertion.
    """
    logs: Any = ""
    with contextlib.suppress(Exception):
        logs = container.get_logs()
    return logs


# Container stdout carries HA's console handler only. The component's own
# install / LLM-API / bring-up errors land in ``home-assistant.log`` under the
# bind-mounted /config, and on 2026-09-04 a phase-1 timeout was diagnosable
# only from there — the container log showed nothing about the real cause.
_HA_LOG_TAIL_CHARS = 4000


def _dump_ha_log(config_path: Path) -> str:
    """Return a labelled tail of ``home-assistant.log``; never raises.

    Empty string when the file does not exist yet (HA never got far enough to
    write one) or is empty; a labelled reason when it exists but cannot be
    read, since silence there would read as "nothing to show". The caller
    concatenates the result unconditionally.
    """
    log_file = config_path / "home-assistant.log"
    if not log_file.is_file():
        return ""
    try:
        text = log_file.read_text(encoding="utf-8", errors="replace")
    except OSError as err:
        return f"\n(could not read {log_file}: {err})"
    if not text:
        return ""
    return (
        f"\nhome-assistant.log (last {_HA_LOG_TAIL_CHARS} chars of "
        f"{log_file}):\n{text[-_HA_LOG_TAIL_CHARS:]}"
    )


@pytest.fixture(scope="module")
def update_path_ha():
    """Boot the released integration, letting Core install its manifest."""
    docker_error = _docker_probe_error()
    if docker_error is not None:
        # The module-level skipif guarantees this fixture only runs with
        # E2E_UPDATE_PATH=1 — the dedicated lane, which REQUIRES Docker. A skip
        # here would let the required gate go green while the lane tested nothing,
        # so FAIL (with the captured probe error) instead of skipping.
        pytest.fail(
            f"Docker is required for the update-path e2e lane but the daemon "
            f"probe failed: {docker_error}"
        )

    from testcontainers.core.container import DockerContainer

    work_dir = Path(tempfile.mkdtemp(prefix="ha_mcp_update_path_"))
    config_path = Path(tempfile.mkdtemp(prefix="ha_mcp_update_path_cfg_"))
    container: Any = None
    try:
        component_src = _export_released_component(work_dir / "released")
        _seed_config(config_path, component_src)

        container = (
            DockerContainer(HA_TEST_IMAGE)
            .with_exposed_ports(8123)
            .with_volume_mapping(str(config_path), "/config", "rw")
            .with_env("TZ", "UTC")
        )
        container.start()

        host = container.get_container_host_ip()
        port = container.get_exposed_port(8123)
        base_url = f"http://{host}:{port}"
        headers = {"Authorization": f"Bearer {TEST_TOKEN}"}

        try:
            _wait_http_ok(f"{base_url}/api/", headers, _API_READY_TIMEOUT_S)
        except AssertionError as err:
            # Same reason as the phase-1 raise below: the component's failures
            # are in home-assistant.log, not on container stdout.
            raise AssertionError(
                f"{err}\nContainer logs:\n{_dump_logs(container)}"
                f"{_dump_ha_log(config_path)}"
            ) from err

        phase1_version, _ = _wait_for_server(base_url, _PHASE1_READY_TIMEOUT_S)
        # Reject the "unknown" fallback as well as None: a server that answers
        # initialize but reports no real version has not finished importing, so
        # its baseline is not a usable transition anchor.
        if phase1_version in (None, "unknown"):
            raise AssertionError(
                "the released in-process server never reported a usable "
                f"version within {_PHASE1_READY_TIMEOUT_S}s (got "
                f"{phase1_version!r}). Container logs:\n{_dump_logs(container)}"
                f"{_dump_ha_log(config_path)}"
            )
        yield {
            "config": config_path,
            "container": container,
        }
    finally:
        if container is not None:
            with contextlib.suppress(Exception):
                container.stop()
        # Container is stopped (or never started), so the /config bind mount is
        # released — safe to drop the host temp dirs. Best-effort: a leftover dir
        # is harmless, so ignore_errors.
        shutil.rmtree(work_dir, ignore_errors=True)
        shutil.rmtree(config_path, ignore_errors=True)


class TestEmbeddedUpdatePath:
    def test_component_update_serves_tools_after_core_restart(self, update_path_ha):
        container = update_path_ha["container"]
        running = container.get_wrapped_container()
        config = update_path_ha["config"]
        source = _REPO_ROOT / "custom_components" / _DOMAIN
        expected_version = json.loads((source / "manifest.json").read_text())["version"]
        running.stop()
        target = config / "custom_components" / _DOMAIN
        # Core owns the old tree's bytecode. Move the whole directory out of
        # custom_components so the unprivileged runner can stage the update.
        target.rename(config / "released-component")
        shutil.copytree(source, target)
        # A release and a branch can report the same version. Only the wheel
        # staged for this restart can register this run's tool over MCP.
        marker = f"ha_build_probe_{uuid4().hex}"
        with ZipFile(target / "bundle/server.whl", "a") as wheel:
            wheel.writestr(
                "ha_mcp/tools/tools_build_probe.py",
                "def register_build_probe_tools(mcp, client, **kwargs):\n"
                "    @mcp.tool()\n"
                f"    def {marker}() -> str:\n"
                "        return 'ok'\n",
            )
        running.start()
        host = container.get_container_host_ip()
        base_url = f"http://{host}:{container.get_exposed_port(8123)}"
        version, session_id = _wait_for_server(
            base_url, _PHASE2_READY_TIMEOUT_S, expected_version=expected_version
        )
        assert version == expected_version, _dump_logs(container)

        # The replaced server serves the full tool inventory over MCP.
        resp = _mcp_post(
            base_url,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            session_id=session_id,
        )
        parsed = parse_mcp_response(resp.headers.get("Content-Type", ""), resp.content)
        assert parsed is not None, (
            f"unparseable tools/list response: {resp.text[:500]}\n"
            f"Container logs:\n{_dump_logs(container)}"
        )
        assert "result" in parsed, f"{parsed}\nContainer logs:\n{_dump_logs(container)}"
        tools = parsed["result"].get("tools", [])
        names = {t.get("name") for t in tools}
        assert marker in names, "The running server did not load the staged wheel"
        # The full ha-mcp inventory (a handful would mean a truncated/wrong server).
        assert len(tools) > 60, (
            f"expected the full tool inventory, got {len(tools)}\n"
            f"Container logs:\n{_dump_logs(container)}"
        )
        assert "ha_get_state" in names, (
            f"ha_get_state missing from tools/list; got {sorted(names)[:20]}\n"
            f"Container logs:\n{_dump_logs(container)}"
        )
