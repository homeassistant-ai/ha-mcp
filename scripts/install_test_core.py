#!/usr/bin/env python3
"""Install the Core the tests run on over the locked environment.

``uv.lock`` holds the stable Core that Renovate pins. While the minimum in
``hacs.json`` is a newer beta, the unit, app and type checks need that beta
(``core_to_test`` in ``tests/test_constants.py``). Without an argument this
installs it, and does nothing once the pin has caught up; the beta lane passes
the current beta's version.

Run ``uv sync`` first and set ``UV_NO_SYNC=1`` after it: a plain ``uv run`` puts
the locked Core back. In a GitHub job the script sets that for the steps after
it.
"""

from __future__ import annotations

import os
import runpy
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _pip_install(*requirements: str) -> None:
    command = ["uv", "pip", "install", "--python", sys.executable, *requirements]
    subprocess.run(command, check=True, cwd=_REPO_ROOT)


def main() -> None:
    constants = runpy.run_path(str(_REPO_ROOT / "tests" / "test_constants.py"))
    core = sys.argv[1] if len(sys.argv) > 1 else constants["TEST_CORE_VERSION"]
    # Not the installed version: an interrupted run leaves Core at ``core`` and
    # the integrations' libraries behind.
    if core == constants["PINNED_CORE_VERSION"]:
        print(f"uv.lock already holds Core {core}.")
        return
    # Core's test plugin is built from the same Core release, so both move
    # together.
    packages = [f"homeassistant=={core}", f"pytest-homeassistant=={core}"]
    _pip_install(*packages)
    # The integrations the unit tests run, at the manifest pins of the Core just
    # installed. Restating Core's pins keeps them from moving it.
    sync_script = _REPO_ROOT / "scripts" / "sync_dev_integration_pins.py"
    integrations = subprocess.run(
        [sys.executable, str(sync_script), "--installed-requirements"],
        check=True,
        stdout=subprocess.PIPE,
        text=True,
    ).stdout.split("\n")
    _pip_install(*packages, *(line for line in integrations if line.strip()))
    if github_env := os.environ.get("GITHUB_ENV"):
        with open(github_env, "a", encoding="utf-8") as env:
            # BETA_CORE tells the pin-sync tests that the Core differs from the
            # pin on purpose.
            env.write(f"UV_NO_SYNC=1\nBETA_CORE={core}\n")
    print(f"Installed Core {core} over the locked environment.")


if __name__ == "__main__":
    main()
