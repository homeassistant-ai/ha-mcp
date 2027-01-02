"""Exercise release metadata and image inputs without starting a VM or network."""

import importlib.metadata
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.test_constants import core_to_test

from ._ratchet_repo import commit
from ._workflows import load_workflow

_ROOT = Path(__file__).resolve().parents[4]
_BUILDER = _ROOT / "tests/haos_image_build/build_image.py"


def _run_builder(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Run the builder as ``python3 tests/haos_image_build/build_image.py`` does,
    with its directory on the import path for the modules beside it."""
    monkeypatch.syspath_prepend(str(_BUILDER.parent))
    return runpy.run_path(str(_BUILDER))


@pytest.mark.parametrize("beta", [False, True])
def test_image_builder_uses_stable_defaults_or_explicit_beta(
    monkeypatch: pytest.MonkeyPatch, beta: bool
) -> None:
    for name in (
        "HAOS_BUILD_OS_VERSION",
        "HAOS_BUILD_SUPERVISOR_CHANNEL",
        "HAOS_BUILD_SUPERVISOR_MIN_VERSION",
        "HAOS_BUILD_CORE_VERSION",
    ):
        monkeypatch.delenv(name, raising=False)
    if beta:
        monkeypatch.setenv("HAOS_BUILD_OS_VERSION", "18.3.rc1")
        monkeypatch.setenv("HAOS_BUILD_SUPERVISOR_CHANNEL", "beta")
        monkeypatch.setenv("HAOS_BUILD_SUPERVISOR_MIN_VERSION", "2026.09.0")
        monkeypatch.setenv("HAOS_BUILD_CORE_VERSION", "2026.10.0b1")
    builder = _run_builder(monkeypatch)
    os_version = "18.3.rc1" if beta else builder["STABLE_HAOS_VERSION"]
    assert builder["HAOS_QCOW2_URL"] == (
        "https://github.com/home-assistant/operating-system/releases/download/"
        f"{os_version}/haos_ova-{os_version}.qcow2.xz"
    )
    assert builder["SUPERVISOR_CHANNEL"] == ("beta" if beta else "stable")
    assert builder["SUPERVISOR_MIN_VERSION"] == (
        "2026.09.0" if beta else builder["STABLE_SUPERVISOR_VERSION"]
    )
    assert builder["CORE_VERSION"] == (
        "2026.10.0b1" if beta else core_to_test(builder["STABLE_CORE_VERSION"])
    )


@pytest.mark.parametrize(
    ("pin", "minimum", "tested"),
    [
        # Master needs a beta that Renovate's pin has not reached.
        ("2026.12.4", "2027.1.0b0", "2027.1.0b0"),
        ("2026.9.4", "2026.10.0b0", "2026.10.0b0"),
        # Core released and Renovate moved the pin.
        ("2027.1.0", "2027.1.0b0", "2027.1.0"),
        ("2026.12.4", "2026.12.1", "2026.12.4"),
        # A nightly in the beta channel.
        ("2027.1.0.dev202612010300", "2027.1.0b0", "2027.1.0b0"),
    ],
)
def test_the_lanes_test_a_core_that_ha_mcp_installs_on(
    tmp_path: Path, pin: str, minimum: str, tested: str
) -> None:
    (tmp_path / "tests").mkdir()
    constants = tmp_path / "tests/test_constants.py"
    shutil.copy(_ROOT / "tests/test_constants.py", constants)
    (tmp_path / "hacs.json").write_text(json.dumps({"homeassistant": minimum}))

    assert runpy.run_path(str(constants))["core_to_test"](pin) == tested


@pytest.mark.parametrize(
    ("version", "minimum"),
    [("9.9.9", "2099.1.0b0"), ("9.10.0.dev12", "2099.2.0b0")],
)
def test_an_app_gets_the_minimum_of_the_version_it_offers(
    tmp_path: Path, version: str, minimum: str
) -> None:
    """Supervisor reads an app's minimum from master. Master can need a newer
    Core than the release, whose users would then be refused its app."""
    job = load_workflow("_update-addon-config.yml")["jobs"]["update-addon-config"]
    script = next(s["run"] for s in job["steps"] if "yq -i" in s.get("run", ""))
    script = script.replace("${{ inputs.version }}", version)
    script = script.replace("${{ inputs.config_path }}", "config.yaml")
    script = re.sub(r"\$\{\{.*?\}\}", "", script)
    config = tmp_path / "config.yaml"
    config.write_text('version: "9.9.8"\nhomeassistant: "2026.12.1"\n')
    hacs = tmp_path / "hacs.json"
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for needed, tag in (("2099.1.0b0", ["v9.9.9"]), ("2099.2.0b0", [])):
        hacs.write_text(json.dumps({"homeassistant": needed}))
        subprocess.run(["git", "add", "hacs.json"], cwd=tmp_path, check=True)
        commit(tmp_path)
        for name in tag:
            subprocess.run(["git", "tag", name], cwd=tmp_path, check=True)
    # The tag is here already, and nothing is pushed. Only the runner has yq:
    # yq -i '.key = "value"' file.
    stubs = """
    git() { case $1 in fetch | push) ;; *) command git "$@" ;; esac; }
    yq() { local key=${2%% = *}; sed -i "s/^${key#.}: .*/${key#.}: ${2#* = }/" "$3"; }
    """

    subprocess.run(["bash", "-ec", stubs + script], cwd=tmp_path, check=True)

    assert yaml.safe_load(config.read_text()) == {
        "version": version,
        "homeassistant": minimum,
    }


@pytest.mark.parametrize("pinned", [True, False])
def test_the_test_core_comes_with_its_integrations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pinned: bool
) -> None:
    """Core alone at the new version would run the tests on the old libraries.
    That is what an interrupted install leaves, so a second run installs both."""
    constants = runpy.run_path(str(_ROOT / "tests/test_constants.py"))
    core = constants["PINNED_CORE_VERSION"] if pinned else "2099.1.0b0"
    installs: list[list[str]] = []

    def run(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        if command[0] == "uv":
            installs.append(command)
        return subprocess.CompletedProcess(command, 0, stdout="zha==9.9\n")

    monkeypatch.setattr(subprocess, "run", run)
    # Core itself is there already, as after an interrupted run.
    monkeypatch.setattr(importlib.metadata, "version", lambda _package: core)
    monkeypatch.setattr(sys, "argv", ["install_test_core.py", core])
    monkeypatch.setenv("GITHUB_ENV", str(tmp_path / "env"))

    runpy.run_path(str(_ROOT / "scripts/install_test_core.py"), run_name="__main__")

    if pinned:
        assert not installs, "the locked Core needs nothing installed"
        assert not (tmp_path / "env").exists()
    else:
        assert f"homeassistant=={core}" in installs[-1]
        assert "zha==9.9" in installs[-1]
        # Without it the next `uv run` puts the locked Core back.
        assert "UV_NO_SYNC=1" in (tmp_path / "env").read_text()


@pytest.mark.parametrize("version", ["", "../../other", "18.3; echo bad", "None"])
def test_image_builder_rejects_invalid_os_override(
    monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    monkeypatch.setenv("HAOS_BUILD_OS_VERSION", version)
    with pytest.raises(ValueError, match="Invalid HAOS version"):
        _run_builder(monkeypatch)


def _run_beta_step(
    tmp_path: Path, job: str, step: str, beta: dict[str, Any]
) -> tuple[subprocess.CompletedProcess[str], str]:
    stable = {
        "supervisor": "2026.08.0",
        "homeassistant": {"qemux86-64": "2026.9.1"},
        "hassos": {"ova": "18.2"},
    }
    curl = tmp_path / "curl"
    curl.write_text(
        '#!/bin/bash\ncase "${@: -1}" in\n'
        '  https://version.home-assistant.io/beta.json) printf "%s" "$TEST_BETA" ;;\n'
        '  https://version.home-assistant.io/stable.json) printf "%s" "$TEST_STABLE" ;;\n'
        "  *) exit 99 ;;\nesac\n",
        encoding="utf-8",
    )
    curl.chmod(0o755)
    workflow = yaml.safe_load(
        (_ROOT / ".github/workflows/haos-e2e-beta-tests.yml").read_text()
    )
    script = next(
        s["run"] for s in workflow["jobs"][job]["steps"] if s.get("id") == step
    )
    output = tmp_path / "outputs"
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", script],
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "TEST_BETA": json.dumps(beta),
            "TEST_STABLE": json.dumps(stable),
            "GITHUB_OUTPUT": str(output),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result, output.read_text() if output.exists() else ""


@pytest.mark.parametrize(
    ("os_version", "supervisor", "core", "expected"),
    [
        ("18.2", "2026.08.0", "2026.9.1", "true"),
        ("18.3.rc1", "2026.08.0", "2026.9.1", "false"),
        ("18.2", "2026.09.0", "2026.9.1", "false"),
        ("18.2", "2026.08.0", "2026.10.0b1", "false"),
        (None, "2026.08.0", "2026.9.1", None),
        ("garbage", "2026.08.0", "2026.9.1", None),
    ],
)
def test_beta_gate_compares_all_three_releases(
    tmp_path: Path,
    os_version: str | None,
    supervisor: str,
    core: str,
    expected: str | None,
) -> None:
    result, output = _run_beta_step(
        tmp_path,
        "resolve-beta",
        "compare",
        {
            "supervisor": supervisor,
            "homeassistant": {"qemux86-64": core},
            "hassos": {"ova": os_version},
        },
    )
    if expected is None:
        assert result.returncode != 0
        assert "superfluous=true" not in output
    else:
        assert result.returncode == 0, result.stderr
        assert output == f"superfluous={expected}\n"


@pytest.mark.parametrize("job", ["haos-e2e-inaddon-beta", "haos-e2e-embedded-beta"])
def test_beta_resolver_emits_os_for_build_and_cache(tmp_path: Path, job: str) -> None:
    result, output = _run_beta_step(
        tmp_path,
        job,
        "versions",
        {
            "supervisor": "2026.09.0",
            "homeassistant": {"qemux86-64": "2026.10.0b1"},
            "hassos": {"ova": "18.3.rc1"},
        },
    )
    assert result.returncode == 0, result.stderr
    assert set(output.splitlines()) == {
        "os_version=18.3.rc1",
        "supervisor_version=2026.09.0",
        "core_version=2026.10.0b1",
    }
