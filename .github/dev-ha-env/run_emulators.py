"""Run the radio emulators beside a Docker dev environment.

A Docker run has no Supervisor, so the apps ``stage_emulators_repo.py`` stages
cannot be installed there. This builds the same tree and runs each emulator as
a container on the runner, with its ports published on the host, plus the
Matter Server the virtual lights are commissioned through. Home Assistant
reaches them at Docker's bridge gateway (``172.17.0.1``). The ``zha_emulated``
integration is copied into Home Assistant's config once its container exists.

usage: run_emulators.py <work dir> [--print]

``--print`` lists the docker commands and runs nothing.
"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

from stage_emulators_repo import (
    EMULATORS,
    TEST_CONSTANTS,
    ZHA_INSTALLER,
    Emulator,
    pinned,
    stage,
)

# How long the copy of zha_emulated waits for Home Assistant's container.
_HA_WAIT_SECONDS = 1800


def _run(emulator: Emulator, staged: Path) -> list[list[str]]:
    """The commands that build and start one emulator's container."""
    image = f"devenv-{emulator.slug}"
    run = ["docker", "run", "-d", "--name", image]
    if emulator.host_network:
        run += ["--network", "host"]
    for inside, host in emulator.ports:
        run += ["-p", f"{host}:{inside}"]
    for key, value in emulator.environment:
        run += ["-e", f"{key}={value}"]
    build = ["docker", "build", "-q", "-t", image, str(staged / emulator.slug)]
    return [build, [*run, image]]


def commands(staged: Path) -> list[list[str]]:
    """Every container this starts: the emulators, then the Matter Server."""
    started = [
        command
        for emulator in EMULATORS
        if emulator.slug != ZHA_INSTALLER
        for command in _run(emulator, staged)
    ]
    # The Matter Server, with the option the lights' test certificates need.
    matter_server = [
        *("docker", "run", "-d", "--name", "devenv-matter-server"),
        *("--network", "host", "-e", "ENABLE_TEST_NET_DCL=true"),
        pinned(TEST_CONSTANTS, r'^MATTER_SERVER_IMAGE = "([^"]+)"'),
    ]
    return [*started, matter_server]


def _home_assistant() -> str | None:
    """The id of Home Assistant's container, once the E2E bring-up started it."""
    listing = subprocess.run(
        ["docker", "ps", "--format", "{{.ID}} {{.Image}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return next(
        (line.split()[0] for line in listing.splitlines() if "home-assistant" in line),
        None,
    )


def _install_zha_emulated(staged: Path) -> None:
    deadline = time.monotonic() + _HA_WAIT_SECONDS
    while (container := _home_assistant()) is None:
        if time.monotonic() > deadline:
            sys.exit("Home Assistant's container never appeared")
        time.sleep(10)
    component = staged / ZHA_INSTALLER / "zha_emulated"
    target = f"{container}:/config/custom_components"
    subprocess.run(
        ["docker", "exec", container, "mkdir", "-p", "/config/custom_components"],
        check=True,
    )
    subprocess.run(["docker", "cp", str(component), target], check=True)
    print("zha_emulated copied: restart Home Assistant, then add the integration")


def main() -> None:
    args = [arg for arg in sys.argv[1:] if arg != "--print"]
    if len(args) != 1:
        sys.exit(__doc__)
    staged = Path(args[0]).resolve() / "emulators"
    if "--print" in sys.argv:
        for command in commands(staged):
            print(" ".join(command))
        return
    staged.mkdir(parents=True)
    stage(staged)
    for command in commands(staged):
        print("+", " ".join(command), flush=True)
        subprocess.run(command, check=True)
    _install_zha_emulated(staged)
    print("EMULATORS READY", flush=True)


if __name__ == "__main__":
    main()
