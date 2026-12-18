"""Hold a live HA test instance up for dev-ha-env.yml, from track_ref's commit.

The workflow copies this file into the tracked checkout's tests/src/e2e/ and
runs it with pytest, so the E2E session fixture does the whole bring-up for the
selected backend: the Docker container (standalone, standalone through
ha-mcp-oauth with DEVENV_OAUTH, or embedded server) or HAOS
(external, embedded or app). It writes the local targets to tunnel to
DEVENV_TARGETS and keeps the instance up. Standalone and embedded servers
run in developer mode and follow the run's switch ref in the fork. Switching
the embedded server replaces the component and restarts Core. A failed
switch retries the previous commit. Use the Marketplace to test installation
and updates, and an app repository for the app (docs/dev-ha-env.md, step 5).

Status lines (STATUS {...}) go to the job log.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shlex
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import requests
from haos_runtime import (
    HA_MCP_SERVER_DOMAIN,
    SSH_ADDON_PASSWORD,
    SSH_ADDON_USER,
    SSHPASS_BIN,
    _home_assistant_ws_command,
    _ssh_debug_host_port,
    _ws_connect_error_is_transient,
    wait_for_addon_mcp_ready,
)
from websockets.exceptions import WebSocketException

from . import _conftest_embedded, _conftest_haos, _conftest_testcontainer
from ._conftest_embedded import _wait_for_embedded_webhook_ready
from ._conftest_readiness import _wait_for_ha_api_ready
from ._conftest_topology import _request_restart, wait_for_core_job

SRC = Path(__file__).resolve().parents[3]
COMPONENT = Path("custom_components") / HA_MCP_SERVER_DOMAIN
# A stale component applied at boot is retried this many times.
MAX_TRIES = 3
# The fork ref the holder follows. Only those who can push to the
# fork can set it, as with track_ref; a commit named through HA or a tunnel
# could be any commit of the fork network, which the fork serves by SHA.
SWITCH_REF = f"refs/dev-ha-env/{os.environ.get('GITHUB_RUN_ID', 'local')}"
SWITCH_POLL_SECONDS = 10

# Agents meet strict best-practices mode by default; the E2E suite pins it off.
STRICT_BPS = os.environ.get("DEVENV_STRICT_BPS", "true") == "true"
# server=oauth: the standalone server runs ha-mcp-oauth behind its tunnel.
OAUTH = os.environ.get("DEVENV_OAUTH") == "1"
_conftest_embedded._EMBEDDED_FEATURE_FLAGS["enable_strict_mandatory_bps"] = STRICT_BPS
# Developer mode exposes ha_dev_manage_mcp_server, which reports the build the
# server runs and restarts it, as on a developer's own instance.
_conftest_embedded._EMBEDDED_FEATURE_FLAGS["enable_dev_mode"] = True


def git(*args: str) -> str:
    return subprocess.check_output(["git", "-C", str(SRC), *args], text=True).strip()


def log(**status: object) -> None:
    print("STATUS", json.dumps(status), flush=True)


def _wait_for_oauth_discovery(
    server: subprocess.Popen | None, url: str, timeout: int
) -> None:
    """Wait until ha-mcp-oauth serves its discovery document, or raise why not.

    The MCP endpoint answers 401 without a Bearer token, which only a consent
    flow mints, so the discovery document is the readiness signal.
    """
    last = "no response"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if server is not None and server.poll() is not None:
            raise RuntimeError(
                f"ha-mcp-oauth exited with {server.returncode}; see server.log"
            )
        try:
            status = requests.get(url, timeout=5).status_code
            if status == 200:
                return
            last = f"HTTP {status}"
        except requests.RequestException as err:
            last = f"{type(err).__name__}: {err}"
        time.sleep(2)
    raise RuntimeError(f"oauth server did not answer at {url} ({last}); see server.log")


def _boot_gate(url: str, timeout: int, **kwargs: Any) -> bool:
    """The session fixture's embedded-server gate, made non-fatal.

    A server that never comes up must not take Home Assistant down with it:
    the run reports it and the instance stays up for the fix.
    """
    if not _wait_for_embedded_webhook_ready(url, timeout, **kwargs):
        log(ready=False, error=f"embedded server did not answer within {timeout}s")
    return True


_conftest_testcontainer._wait_for_embedded_webhook_ready = _boot_gate
_conftest_haos._wait_for_embedded_webhook_ready = _boot_gate


def haos_shell(command: str, data: bytes | None = None, timeout: float = 300) -> str:
    """Run ``command`` in the HAOS host via the Advanced SSH app, feeding ``data``."""
    proc = subprocess.run(
        [
            SSHPASS_BIN,
            "-e",
            "ssh",
            "-o",
            "StrictHostKeyChecking=no",
            "-o",
            "UserKnownHostsFile=/dev/null",
            "-o",
            "LogLevel=ERROR",
            "-p",
            str(_ssh_debug_host_port()),
            f"{SSH_ADDON_USER}@127.0.0.1",
            command,
        ],
        input=data,
        capture_output=True,
        timeout=timeout,
        env={**os.environ, "SSHPASS": SSH_ADDON_PASSWORD},
        check=False,
    )
    if proc.returncode:
        raise RuntimeError(
            f"{command!r} failed: {proc.stderr.decode(errors='replace')}"
        )
    return proc.stdout.decode()


def _haos_jobs(timeout: float) -> list[dict[str, Any]]:
    """Ask Supervisor directly when Core cannot relay the request."""
    raw = haos_shell("ha jobs info --raw-json", timeout=timeout)
    try:
        jobs = json.loads(raw)["data"]["jobs"]
    except (KeyError, TypeError, ValueError) as err:
        raise RuntimeError("Could not read Supervisor jobs from the HA CLI") from err
    if not isinstance(jobs, list):
        raise RuntimeError("Supervisor did not return a job list")
    return jobs


def tar_dir(path: Path, arcname: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        tar.add(path, arcname=arcname)
    return buf.getvalue()


class Instance:
    def __init__(self, env: dict) -> None:
        self.env = env
        self.backend = env["backend"]
        self.haos = self.backend.startswith("haos")
        self.base_url = env["base_url"]
        if self.haos:
            # The fixture's HAOS login token expires after about 30 minutes,
            # and this instance outlives it by hours.
            env["token"] = _home_assistant_ws_command(
                self.base_url,
                env["token"],
                {
                    "type": "auth/long_lived_access_token",
                    "client_name": "dev-ha-env",
                    "lifespan": 30,
                },
            )
        self.headers = {"Authorization": f"Bearer {env['token']}"}
        self.server: subprocess.Popen | None = None
        self.active_component: tuple[str, list[str]] | None = None

    @property
    def standalone(self) -> bool:
        return self.backend in ("container", "haos")

    @property
    def embedded(self) -> bool:
        return self.backend in ("embedded", "haos_embedded")

    def targets(self) -> dict[str, str]:
        if self.standalone:
            mcp = f"http://127.0.0.1:{os.environ['MCP_PORT']}"
            path = os.environ["MCP_SECRET_PATH"]
        elif self.embedded:
            mcp, _, rest = self.env["embedded_webhook_url"].partition("/api/webhook/")
            path = f"/api/webhook/{rest}"
        else:
            url = self.env["addon_mcp_url"]
            mcp = url[: url.index("/", len("http://"))]
            path = url[len(mcp) :]
        return {"ha": self.base_url, "mcp": mcp, "mcp_path": path}

    def start_server(self) -> None:
        if not self.standalone:
            return
        env = os.environ | {
            "HOMEASSISTANT_URL": self.base_url,
            "HOMEASSISTANT_TOKEN": self.env["token"],
            "MCP_HOST": "127.0.0.1",
            "ENABLE_STRICT_MANDATORY_BPS": str(STRICT_BPS).lower(),
            "HAMCP_ENABLE_DEV_MODE": "true",
        }
        command = "ha-mcp-web"
        if OAUTH:
            # Per-user tokens come from the consent form; MCP_BASE_URL is the
            # tunnel the workflow opened before launching the holder.
            command = "ha-mcp-oauth"
            env.pop("HOMEASSISTANT_TOKEN")
            env["HA_MCP_DISABLE_SETTINGS_UI"] = "true"
        # The child keeps its own copy of the log handle. Its own process
        # group lets stop_server end uv and the server it starts together.
        with open(SRC.parent / "server.log", "ab") as out:
            self.server = subprocess.Popen(
                ["uv", "run", command],
                cwd=SRC,
                env=env,
                stdout=out,
                stderr=out,
                start_new_session=True,
            )

    def stop_server(self) -> None:
        if self.server is None:
            return
        group = self.server.pid
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(group, sig)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                self.server.poll()  # Reap uv, or the group never empties.
                try:
                    os.killpg(group, 0)
                except ProcessLookupError:
                    return
                time.sleep(0.5)
        raise RuntimeError("the standalone server did not stop")

    def run_commit(self, sha: str) -> None:
        """Prepare the requested checkout and run it on this instance."""
        if self.standalone:
            self.stop_server()
        # Fetch only a commit the checkout lacks, so going back needs no network.
        try:
            git("cat-file", "-e", f"{sha}^{{commit}}")
        except subprocess.CalledProcessError:
            git("fetch", "--quiet", "origin", sha)
        # uv can rewrite uv.lock while it syncs; the commit brings its own.
        git("checkout", "--quiet", "--force", "--detach", sha)
        git("submodule", "update", "--quiet", "--init", "--recursive")
        if self.embedded:
            # The Marketplace can replace the component between pushes. Reuse
            # the running Core only if its installed files still match.
            if (
                self.active_component is not None
                and self.active_component[0] == sha
                and self.active_component == self.deployment(sha)
            ):
                self.wait_server()
                return
            subprocess.run(
                [
                    sys.executable,
                    "scripts/bundle_component.py",
                    "--check",
                    "--archives",
                    "build",
                ],
                cwd=SRC,
                check=True,
            )
            self.update_component()
            self.active_component = self.deployment(sha)
            return
        subprocess.run(["uv", "sync", "--all-extras", "--dev"], cwd=SRC, check=True)
        self.start_server()
        self.wait_server()

    def ha_log(self, level: str, message: str) -> None:
        """Write ``message`` to Home Assistant's log, where the agent reads it."""
        try:
            requests.post(
                f"{self.base_url}/api/services/system_log/write",
                headers=self.headers,
                json={
                    "message": f"dev-ha-env: {message}",
                    "level": level,
                    "logger": "dev_ha_env",
                },
                timeout=30,
            ).raise_for_status()
        except requests.RequestException as err:
            # Core may be restarting; the STATUS line still records it.
            log(ha_log_failed=f"{type(err).__name__}: {err}")

    def in_config(self, script: str, data: bytes = b"") -> str:
        """Run a deployment command in Home Assistant's config directory."""
        root = "/data/homeassistant" if self.haos else "/config"
        container = (
            "hassio_supervisor"
            if self.haos
            else self.env["container"].get_wrapped_container().id
        )
        script = f"cd {root} && {script}"
        command = ["docker", "exec", "-i", container, "sh", "-c", script]
        if self.haos:
            return haos_shell(shlex.join(command), data)
        return subprocess.check_output(command, input=data, timeout=300).decode()

    def deployment(self, sha: str) -> tuple[str, list[str]] | None:
        """Identify a deployment including component-only changes outside the wheel."""
        try:
            files = self.in_config(
                f"cd {COMPONENT} && find . -type f ! -path '*/__pycache__/*' "
                "-exec sha256sum {} +"
            )
        except (subprocess.SubprocessError, RuntimeError, OSError) as err:
            # Without a verified copy we must reinstall on rollback.
            log(component_check_failed=f"{type(err).__name__}: {err}")
            return None
        return (sha, sorted(files.splitlines())) if files else None

    def replace_component(self) -> None:
        """Stage the whole component before replacing it. An overlay leaves old wheels."""
        self.in_config(
            "mkdir -p custom_components && "
            'stage=$(mktemp -d .ha-mcp-XXXXXX) && tar -x -C "$stage" && '
            f'rm -rf {COMPONENT} && mv "$stage/{COMPONENT.name}" {COMPONENT} && '
            'rmdir "$stage"',
            tar_dir(SRC / COMPONENT, COMPONENT.name),
        )

    def update_component(self) -> None:
        """Restart Core on the replacement and wait for the server to answer."""
        # The webhook can already answer while Supervisor still holds the
        # previous restart lock. Leave the installed files alone until it clears.
        via_cli = False
        if self.haos:
            try:
                wait_for_core_job(self.env)
            except (OSError, WebSocketException) as err:
                if not _ws_connect_error_is_transient(err):
                    raise RuntimeError("Core WebSocket connection failed") from err
                # A broken build can take Core's API down with it. Keep the
                # same job guard and restore the files before asking Core to answer.
                wait_for_core_job(self.env, read_jobs=_haos_jobs)
                via_cli = True
        self.active_component = None
        self.replace_component()
        if via_cli:
            # Supervisor waits for the restart, so the old process is already gone.
            haos_shell("ha core restart", timeout=600)
        else:
            self._request_core_restart()
        if not _wait_for_ha_api_ready(self.base_url, self.headers, timeout=600):
            raise RuntimeError("Home Assistant did not come back after the restart")
        self.wait_server()

    def _request_core_restart(self) -> None:
        """Ask Core to restart and wait for the old process to stop answering."""
        try:
            _request_restart(self.env, self.headers).raise_for_status()
        except requests.ConnectionError:
            pass  # Core can drop the connection as it goes down.
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            try:
                requests.get(f"{self.base_url}/api/", headers=self.headers, timeout=5)
            except requests.RequestException:
                break
            time.sleep(2)
        else:
            raise RuntimeError("Home Assistant did not stop for the restart")

    def wait_server(self) -> None:
        if self.standalone:
            target = self.targets()
            if OAUTH:
                _wait_for_oauth_discovery(
                    self.server,
                    target["mcp"] + "/.well-known/oauth-authorization-server",
                    timeout=120,
                )
            elif not _wait_for_embedded_webhook_ready(
                target["mcp"] + target["mcp_path"], timeout=120
            ):
                raise RuntimeError("standalone server did not answer; see server.log")
        if self.embedded and not _wait_for_embedded_webhook_ready(
            self.env["embedded_webhook_url"], timeout=300
        ):
            raise RuntimeError("embedded server did not come back")
        if self.backend == "haos_inaddon":
            wait_for_addon_mcp_ready(timeout=300)


def apply_stale_component(inst: Instance, sha: str) -> None:
    """Apply the branch's component to a HAOS image that holds an earlier one.

    The cached image was baked before this run built its archives, so the
    component is copied in and Core restarted instead of rebuilding the image.
    The instance is not reported ready with the wrong component.
    """
    last_err: Exception | None = None
    for attempt in range(1, MAX_TRIES + 1):
        log(sha=sha, backend=inst.backend, ready=False, updating=["component"])
        try:
            inst.update_component()
            return
        # Transient: HTTP, the SSH copy, timeouts, and the RuntimeError that
        # haos_shell and the readiness checks raise. Bugs propagate.
        except (
            requests.RequestException,
            subprocess.SubprocessError,
            TimeoutError,
            RuntimeError,
        ) as err:
            last_err = err
            log(
                sha=sha,
                ready=False,
                attempt=attempt,
                error=f"{type(err).__name__}: {err}",
            )
    raise RuntimeError("the branch's component could not be applied") from last_err


def switch_server(inst: Instance, current: str, wanted: str) -> str:
    """Run the server on ``wanted``, or on ``current`` again if that
    fails; return that commit and report the outcome in HA's log."""
    log(sha=current, backend=inst.backend, switching_to=wanted)
    kind = "embedded" if inst.embedded else "standalone"
    failures: list[str] = []
    for sha in (wanted, current):
        try:
            inst.run_commit(sha)
        except (
            subprocess.SubprocessError,
            RuntimeError,
            OSError,
            WebSocketException,
        ) as err:
            failures.append(f"{type(err).__name__}: {err}")
            log(sha=sha, backend=inst.backend, ready=False, error=failures[-1])
            if (
                not inst.embedded
                and len(failures) == 1
                and isinstance(err, RuntimeError)
            ):
                # The agent cannot read server.log while the run lasts.
                failures[0] += f"; server.log ends with:\n{server_log_tail()}"
            continue
        log(sha=sha, backend=inst.backend, ready=True)
        if sha == wanted:
            inst.ha_log("warning", f"the {kind} server now runs {wanted}")
        else:
            inst.ha_log(
                "error",
                f"could not switch the {kind} server to {wanted} "
                f"({failures[0]}); it runs {current} again",
            )
        return sha
    inst.ha_log(
        "error",
        f"could not switch the {kind} server to {wanted} ({failures[0]}) "
        f"nor go back to {current} ({failures[1]}); the server may not answer "
        "until the switch ref names a commit that starts",
    )
    return current


def server_log_tail(lines: int = 20) -> str:
    try:
        text = (SRC.parent / "server.log").read_text(errors="replace")
    except OSError as err:
        return f"(unreadable: {err})"
    return "\n".join(text.splitlines()[-lines:])


def follow_switch_ref(inst: Instance, sha: str, deadline: float) -> None:
    """Poll SWITCH_REF until ``deadline`` and switch to each new commit it names.

    A commit is tried once, even when it fails: the ref has to move again.
    """
    handled = sha
    while time.monotonic() < deadline:
        time.sleep(SWITCH_POLL_SECONDS)
        try:
            wanted = git("ls-remote", "origin", SWITCH_REF).split("\t")[0]
        except subprocess.CalledProcessError:
            continue  # GitHub unreachable for a moment; ask again.
        if wanted and wanted != handled:  # A missing ref lists nothing.
            handled = wanted
            sha = switch_server(inst, sha, wanted)


def test_hold_dev_ha_env(ha_container_with_fresh_config: dict[str, Any]) -> None:
    inst = Instance(dict(ha_container_with_fresh_config))
    inst.start_server()
    Path(os.environ["DEVENV_TARGETS"]).write_text(json.dumps(inst.targets()))
    sha = git("rev-parse", "HEAD")
    try:
        if inst.haos and os.environ.get("DEVENV_COMPONENT_STALE") == "1":
            apply_stale_component(inst, sha)
        inst.wait_server()
        if inst.embedded:
            inst.active_component = inst.deployment(sha)
        log(sha=sha, backend=inst.backend, ready=True)
    except Exception as err:  # noqa: BLE001
        # Keep the instance available for a switch to a working build.
        log(sha=sha, backend=inst.backend, ready=False, error=str(err))
    minutes = int(os.environ.get("DEVENV_MINUTES", "340"))
    if inst.standalone or inst.embedded:
        follow_switch_ref(inst, sha, time.monotonic() + 60 * minutes)
    else:
        time.sleep(60 * minutes)
