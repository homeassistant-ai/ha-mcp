"""The dev environment's radio emulators, staged as an app repository.

``.github/dev-ha-env/stage_emulators_repo.py`` is run as a contributor runs it.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from tests.src.e2e.utilities import matter_device, zwave_mock
from tests.test_constants import MATTER_SERVER_IMAGE, ZWAVE_MOCK_IMAGE

_REPO = Path(__file__).resolve().parents[3]
_SCRIPT = _REPO / ".github" / "dev-ha-env" / "stage_emulators_repo.py"
_DOCKER_SCRIPT = _REPO / ".github" / "dev-ha-env" / "run_emulators.py"


def _stage(out: Path, *version: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT), str(out), *version],
        capture_output=True,
        text=True,
        check=False,
    )


def _documented_apps() -> set[str]:
    """The apps the dev-environment guide's table tells a contributor to install."""
    guide = (_REPO / "docs" / "dev-ha-env.md").read_text(encoding="utf-8")
    table = guide.split("## Radios without hardware", 1)[1]
    rows = [line for line in table.splitlines() if line.startswith("| `")]
    return {name for row in rows for name in re.findall(r"`(\w+)`", row.split("|")[1])}


def test_every_documented_emulator_is_staged_on_an_image_the_repository_pins(
    tmp_path: Path,
) -> None:
    """A guide entry with no app, or an app on an image Renovate does not move."""
    out = tmp_path / "emulators"

    assert _stage(out).returncode == 0

    python_pin = re.search(
        r"^ARG PYTHON_BASE=(\S+)", (_REPO / "Dockerfile").read_text(), re.MULTILINE
    )
    assert python_pin is not None
    apps = {path.name for path in out.iterdir() if path.is_dir()}
    assert apps == _documented_apps()
    for app in apps:
        assert f'slug: "{app}"' in (out / app / "config.yaml").read_text()
        image = (out / app / "Dockerfile").read_text().splitlines()[0]
        assert image in {f"FROM {ZWAVE_MOCK_IMAGE}", f"FROM {python_pin.group(1)}"}
    # The second controller is the plain mock in tests/zwave_mock, not a copy
    # that can drift.
    mock = _REPO / "tests" / "zwave_mock" / "server.mjs"
    assert (out / "zwave_mock_b" / "server.mjs").read_bytes() == mock.read_bytes()
    # The E2E rigs run the emulators staged here, not copies.
    rig_files = {
        out / "zwave_mock" / "server.mjs": zwave_mock.SERVER,
        out / "zwave_mock" / "package-lock.json": zwave_mock.PACKAGES
        / "package-lock.json",
        **{
            out / "matter_device" / name: matter_device.SOURCE / name
            for name in ("device.mjs", "package-lock.json")
        },
    }
    for staged, rig in rig_files.items():
        assert staged.read_bytes() == rig.read_bytes(), rig
    assert (out / "zha_emulated" / "zha_emulated" / "manifest.json").is_file()


def test_the_two_zwave_controllers_are_different_networks(tmp_path: Path) -> None:
    """Home Assistant refuses a second entry with the first one's home ID."""
    out = tmp_path / "emulators"
    assert _stage(out).returncode == 0

    home_ids = [
        re.findall(r"homeId: (0x[0-9a-f]+)", (out / app / "server.mjs").read_text())
        for app in ("zwave_mock", "zwave_mock_b")
    ]

    assert all(len(found) == 1 for found in home_ids)
    assert home_ids[0] != home_ids[1]


def test_staging_again_replaces_its_own_tree_and_refuses_anyone_elses(
    tmp_path: Path,
) -> None:
    """A higher version is how an emulator change reaches a running instance."""
    out = tmp_path / "emulators"
    assert _stage(out).returncode == 0
    (out / ".git").mkdir()

    assert _stage(out, "1.0.1").returncode == 0

    assert 'version: "1.0.1"' in (out / "otbr_fake" / "config.yaml").read_text()
    assert (out / ".git").is_dir()

    foreign = tmp_path / "notes"
    foreign.mkdir()
    (foreign / "keep.txt").write_text("mine")
    refused = _stage(foreign)
    assert refused.returncode != 0
    assert "refusing to empty it" in refused.stderr
    assert (foreign / "keep.txt").read_text() == "mine"


def test_a_docker_run_starts_every_documented_emulator(tmp_path: Path) -> None:
    """An emulator the guide offers that a Docker run would never start."""
    printed = subprocess.run(
        [sys.executable, str(_DOCKER_SCRIPT), str(tmp_path), "--print"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()

    started = {line.split()[-1] for line in printed if line.startswith("docker run")}
    # zha_emulated is no container there: it is copied into Home Assistant's.
    containers = {f"devenv-{app}" for app in _documented_apps() - {"zha_emulated"}}
    assert started == containers | {MATTER_SERVER_IMAGE}
    assert not list(tmp_path.iterdir())
