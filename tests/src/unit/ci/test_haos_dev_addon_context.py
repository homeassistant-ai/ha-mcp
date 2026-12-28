"""The HAOS lanes build the dev app from a staged copy of the repo.

Supervisor builds the image with the app directory as the build context, so
every repo file the dev Dockerfile copies must be staged into it. A file left
out fails the build inside HAOS, which the lanes only see as an "unknown
error" from Supervisor.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import socket
import subprocess
import types
from pathlib import Path
from typing import Any

import pytest
from homeassistant.components import auth, websocket_api
from homeassistant.core import HomeAssistant
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.ha_mcp_tools.const import COMPONENT_VERSION
from ha_mcp.client.rest_client import HomeAssistantClient
from tests.src import haos_runtime
from tests.src.e2e import _conftest_topology as topology
from tests.src.unit._hassio_core import supervisor_ok
from tests.src.unit._supervisor_core import (
    core_restart_jobs,
    load_supervisor_api,
    supervisor_requests,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]

# Copied as a tree by its own step.
_STAGED_SEPARATELY = {"src"}


def _repo_files_the_dockerfile_copies() -> set[str]:
    dockerfile = _REPO_ROOT / "homeassistant-addon-dev" / "Dockerfile"
    sources: set[str] = set()
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        words = line.split()
        if not words or words[0] != "COPY" or any("--from=" in w for w in words):
            continue
        sources.update(word.rstrip("/") for word in words[1:-1])
    return sources - _STAGED_SEPARATELY


@pytest.mark.parametrize(
    "module_name",
    ["dev_addon_tree", "haos_runtime"],
    ids=["image bake", "per-PR refresh"],
)
def test_the_staged_dev_app_context_holds_every_file_the_dockerfile_copies(
    module_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.syspath_prepend(str(_REPO_ROOT / "tests" / "haos_image_build"))
    module: types.ModuleType = (
        haos_runtime
        if module_name == "haos_runtime"
        else importlib.import_module(module_name)
    )
    expected = _repo_files_the_dockerfile_copies()
    assert expected, "found no COPY sources in the dev Dockerfile"
    staged = set(module.DEV_ADDON_REPO_FILES) | {
        f"homeassistant-addon/{name}" for name in module.STABLE_ADDON_FILES
    }

    assert sorted(expected - staged) == []


def test_the_staged_dev_app_reports_the_components_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The image bake and the dev env's in-place app update build a server that
    reports the component's version, which the server requires of the component."""
    monkeypatch.syspath_prepend(str(_REPO_ROOT / "tests" / "haos_image_build"))
    module = importlib.import_module("dev_addon_tree")
    # The python base's registry probe is the one network call; keep ECR's.
    base = importlib.import_module("python_base")
    monkeypatch.setattr(base, "python_base_registry", lambda _: base.ECR_PYTHON)

    module.stage_dev_addon_tree(_REPO_ROOT, tmp_path / "app")

    dockerfile = (tmp_path / "app" / "Dockerfile").read_text(encoding="utf-8")
    assert f"ENV HA_MCP_BUILD_VERSION={COMPONENT_VERSION}\n" in dockerfile


def _load_dev_env_holder(monkeypatch: pytest.MonkeyPatch) -> object:
    """Import ``.github/dev-ha-env/hold.py`` as the workflow runs it.

    The workflow copies the file into ``tests/src/e2e/``, so it resolves the
    repo root from that location and uses that package's relative imports;
    compiling it under that path reproduces both without copying.
    """
    from tests.src.e2e._conftest_embedded import _EMBEDDED_FEATURE_FLAGS as flags

    source_path = _REPO_ROOT / ".github" / "dev-ha-env" / "hold.py"
    run_path = _REPO_ROOT / "tests" / "src" / "e2e" / "hold.py"
    # The holder edits the shared flags at import; restore them afterwards.
    monkeypatch.setitem(
        flags, "enable_strict_mandatory_bps", flags["enable_strict_mandatory_bps"]
    )
    monkeypatch.setitem(flags, "enable_dev_mode", False)
    monkeypatch.syspath_prepend(str(_REPO_ROOT / "tests" / "src"))
    module = types.ModuleType("tests.src.e2e._dev_env_holder")
    module.__file__ = str(run_path)
    module.__package__ = "tests.src.e2e"
    exec(
        compile(source_path.read_text(encoding="utf-8"), str(run_path), "exec"),
        module.__dict__,
    )
    return module


def test_the_dev_env_runs_its_embedded_server_in_developer_mode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """docs/dev-ha-env.md updates the embedded server with ha_dev_manage_mcp_server,
    which only a server in developer mode exposes."""
    from tests.src.e2e._conftest_embedded import _EMBEDDED_FEATURE_FLAGS as flags

    _load_dev_env_holder(monkeypatch)

    assert flags["enable_dev_mode"] is True


class _SwitchedInstance:
    """Stands in for the holder's Instance: records which commits it ran."""

    backend = "container"
    embedded = False

    def __init__(self, failing: dict[str, Exception]) -> None:
        self.failing = failing
        self.ran: list[str] = []
        self.ha_messages: list[tuple[str, str]] = []

    def run_commit(self, sha: str) -> None:
        self.ran.append(sha)
        if sha in self.failing:
            raise self.failing[sha]

    def ha_log(self, level: str, message: str) -> None:
        self.ha_messages.append((level, message))


_START, _NEXT, _LATER = "a" * 40, "b" * 40, "c" * 40


def test_a_standalone_switch_that_fails_runs_the_previous_commit_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder: Any = _load_dev_env_holder(monkeypatch)
    sync_failed = subprocess.CalledProcessError(1, ["uv", "sync"])
    inst = _SwitchedInstance({_NEXT: sync_failed})

    assert holder.switch_server(inst, _START, _NEXT) == _START

    assert inst.ran == [_NEXT, _START]
    level, message = inst.ha_messages[-1]
    assert level == "error"
    assert "CalledProcessError" in message
    assert f"runs {_START} again" in message


def test_a_commit_that_does_not_start_reports_the_end_of_the_server_log(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    holder: Any = _load_dev_env_holder(monkeypatch)
    monkeypatch.setattr(holder, "server_log_tail", lambda: "ImportError: boom")
    no_answer = RuntimeError("standalone server did not answer")
    inst = _SwitchedInstance({_NEXT: no_answer, _START: no_answer})

    assert holder.switch_server(inst, _START, _NEXT) == _START

    level, message = inst.ha_messages[-1]
    assert level == "error"
    assert message.count("ImportError: boom") == 1
    assert f"nor go back to {_START}" in message


def test_an_embedded_run_follows_the_documented_ref_after_boot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """docs/dev-ha-env.md, step 5: each commit pushed to refs/dev-ha-env/<run-id>
    is tried once, also when it fails."""
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("DEVENV_TARGETS", str(tmp_path / "targets.json"))
    holder: Any = _load_dev_env_holder(monkeypatch)
    monkeypatch.setattr(holder.Instance, "wait_server", lambda self: None)
    monkeypatch.setattr(holder.Instance, "in_config", lambda self, script: "initial")
    monkeypatch.setattr(
        holder, "time", types.SimpleNamespace(monotonic=lambda: 0, sleep=lambda _: None)
    )
    docs = (_REPO_ROOT / "docs" / "dev-ha-env.md").read_text(encoding="utf-8")
    assert ":refs/dev-ha-env/<run-id>" in docs
    assert holder.SWITCH_REF == "refs/dev-ha-env/4242"

    class _Polled(Exception):
        pass

    polls = iter([_START, "", _NEXT, _NEXT, _LATER, _LATER])

    def git(*args: str) -> str:
        if args == ("rev-parse", "HEAD"):
            return _START
        assert args == ("ls-remote", "origin", "refs/dev-ha-env/4242")
        sha = next(polls, None)
        if sha is None:
            raise _Polled
        return f"{sha}\trefs/dev-ha-env/4242" if sha else ""

    monkeypatch.setattr(holder, "git", git)
    switches: list[tuple[str, str]] = []

    def switch(inst: object, current: str, wanted: str) -> str:
        switches.append((current, wanted))
        return current if wanted == _LATER else wanted

    monkeypatch.setattr(holder, "switch_server", switch)

    with pytest.raises(_Polled):
        holder.test_hold_dev_ha_env(
            {
                "backend": "embedded",
                "base_url": "http://localhost",
                "token": "test",
                "embedded_webhook_url": "http://localhost/api/webhook/test",
            }
        )

    assert switches == [(_START, _NEXT), (_NEXT, _LATER)]


@pytest.fixture
async def haos_holder(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Any, Any]:
    """Authenticate the dev holder against Core before switching builds."""
    holder: Any = _load_dev_env_holder(monkeypatch)
    websocket_api.async_register_command(
        hass, auth.websocket_create_long_lived_access_token
    )
    inst = await asyncio.to_thread(
        holder.Instance,
        {
            "backend": "haos_embedded",
            "base_url": core_client.base_url,
            "token": core_client.token,
        },
    )
    return holder, inst


async def test_a_busy_haos_restart_keeps_the_installed_component_intact(
    hass: HomeAssistant,
    haos_holder: tuple[Any, Any],
    aioclient_mock: AiohttpClientMocker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The webhook can be healthy before Supervisor admits another restart."""
    _, inst = haos_holder
    await load_supervisor_api(
        hass,
        aioclient_mock,
        monkeypatch,
        {("get", "/jobs/info"): core_restart_jobs(done=False)},
    )
    clock = [0.0]

    def expire(_: float) -> None:
        clock[0] = float("inf")

    def replace() -> None:
        pytest.fail("Replaced the component while Supervisor was still restarting Core")

    monkeypatch.setattr(inst, "replace_component", replace)
    monkeypatch.setattr(
        topology,
        "time",
        types.SimpleNamespace(monotonic=lambda: clock[0], sleep=expire),
    )
    with pytest.raises(RuntimeError, match="home_assistant_core_restart"):
        await asyncio.to_thread(inst.update_component)
    assert supervisor_requests(aioclient_mock) == [("get", "/jobs/info")]


# The holder's long-lived token defers saving its usage for a minute. Core
# flushes it on stop only after loading the auth store, which the test hass skips.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_haos_recovers_the_component_when_core_cannot_answer(
    haos_holder: tuple[Any, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreachable Core must not prevent restoring the working files."""
    holder, inst = haos_holder
    # Core's WebSocket refuses; its REST API answers once the restart is done.
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
    inst.env["base_url"] = f"http://127.0.0.1:{port}"
    clock = [0.0]
    monkeypatch.setattr(
        "haos_runtime.time",
        types.SimpleNamespace(
            monotonic=lambda: clock[0],
            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
        ),
    )
    events: list[str] = []
    finished = iter([False, True])

    def host(command: str, *, timeout: float) -> str:
        if command == "ha jobs info --raw-json":
            done = next(finished)
            events.append("idle" if done else "busy")
            return json.dumps(supervisor_ok(core_restart_jobs(done=done, nested=True)))
        assert command == "ha core restart"
        events.append("restart")
        return ""

    monkeypatch.setattr(holder, "haos_shell", host)
    monkeypatch.setattr(inst, "replace_component", lambda: events.append("restore"))
    monkeypatch.setattr(inst, "wait_server", lambda: events.append("webhook"))

    await asyncio.to_thread(inst.update_component)

    assert events == ["busy", "idle", "restore", "restart", "webhook"]


@pytest.mark.parametrize(
    ("failure", "replaced", "expected"),
    [
        ("invalid", False, ["working"]),
        ("invalid", True, ["working", "working"]),
        ("broken", False, ["working", "broken", "working"]),
    ],
    ids=["build fails", "Marketplace replaced the component", "webhook fails"],
)
def test_a_failed_switch_reinstalls_the_previous_bundle_only_if_replaced(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str,
    replaced: bool,
    expected: list[str],
) -> None:
    """A healthy webhook may belong to a different Marketplace build."""
    holder: Any = _load_dev_env_holder(monkeypatch)
    monkeypatch.setattr(holder, "SRC", tmp_path)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    holder.git("init", "--quiet")
    holder.git("config", "user.name", "Test")
    holder.git("config", "user.email", "test@example.invalid")
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "bundle_component.py").write_text(
        "from pathlib import Path\n"
        "source = Path('source').read_text()\n"
        "if source == 'invalid':\n"
        "    raise SystemExit('invalid bundle')\n"
        "Path('built').write_text(source)\n",
        encoding="utf-8",
    )

    def commit(source: str) -> str:
        (tmp_path / "source").write_text(source, encoding="utf-8")
        holder.git("add", "source", "scripts")
        holder.git("commit", "-qm", source)
        return holder.git("rev-parse", "HEAD")

    current = commit("working")
    wanted = commit(failure)
    inst = holder.Instance(
        {"backend": "embedded", "base_url": "http://localhost", "token": "test"}
    )
    deployed: list[str] = []
    messages: list[str] = []
    config = tmp_path / "config"
    installed = config / holder.COMPONENT / "__init__.py"
    installed.parent.mkdir(parents=True)

    def in_config(script: str) -> str:
        return subprocess.check_output(["sh", "-c", script], cwd=config, text=True)

    def deploy() -> None:
        deployed.append((tmp_path / "built").read_text(encoding="utf-8"))
        installed.write_text(deployed[-1], encoding="utf-8")
        if deployed[-1] == "broken":
            raise RuntimeError("webhook did not answer")

    monkeypatch.setattr(inst, "in_config", in_config)
    monkeypatch.setattr(inst, "update_component", deploy)
    monkeypatch.setattr(inst, "wait_server", lambda: None)
    monkeypatch.setattr(inst, "ha_log", lambda level, message: messages.append(message))
    inst.run_commit(current)
    cache = installed.parent / "__pycache__"
    cache.mkdir()
    (cache / "module.pyc").write_bytes(b"runtime cache")
    if replaced:
        installed.write_text("another", encoding="utf-8")
    assert holder.switch_server(inst, current, wanted) == current
    assert installed.read_text(encoding="utf-8") == "working"
    assert deployed == expected
    assert holder.git("rev-parse", "HEAD") == current
    assert wanted in messages[-1] and current in messages[-1]
    assert "embedded" in messages[-1] and "server.log" not in messages[-1]
