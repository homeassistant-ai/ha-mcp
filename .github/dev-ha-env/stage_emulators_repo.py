"""Stage the radio emulators as an app (add-on) repository a HAOS dev env can install.

A dev environment has no radio. These apps stand in below Home Assistant's own
integrations, the way each one's upstream tests do, so Z-Wave, Zigbee, Matter
and a Thread border router can be driven live with no hardware:

- ``zwave_mock``: a Z-Wave JS server on zwave-js's mock controller (port 3000).
  When inclusion starts, a device joins and runs the S2 key exchange.
- ``zwave_mock_b``: the plain mock in ``tests/zwave_mock`` (one switch node, no
  joining device), as a second controller (port 3001).
- ``matter_device`` / ``matter_device_b``: matter.js virtual on/off lights,
  commissionable over IP.
- ``otbr_fake``: the OpenThread Border Router's REST API (port 8081).
- ``zha_emulated``: copies the ``zha_emulated`` integration into the config
  directory; it runs Core's ``zha`` on an in-memory zigpy radio.

Push the tree this writes to a branch of your fork and add that branch as an
app repository in the running Home Assistant. A Docker run starts the same
tree as containers (``run_emulators.py``). See docs/dev-ha-env.md.

usage: stage_emulators_repo.py <out dir> [version]

Stage again with a higher version (default 1.0.0) to offer the apps as an update.
"""

from __future__ import annotations

import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from staging import replace_staging

REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCES = Path(__file__).resolve().parent / "emulators"
ZWAVE_MOCK = REPO_ROOT / "tests" / "zwave_mock"
TEST_CONSTANTS = REPO_ROOT / "tests" / "test_constants.py"
MARKER = "name: ha-mcp dev env radio emulators\n"
ZHA_INSTALLER = "zha_emulated"

_NODE = """FROM {image}
WORKDIR /srv/app
COPY package.json package-lock.json {script} ./
RUN npm ci --no-audit --no-fund
CMD ["node", "{script}"]
"""
_PYTHON = """FROM {image}
WORKDIR /srv/app
COPY {script} ./
CMD ["python3", "-u", "{script}"]
"""
_INSTALLER = (
    "FROM {image}\n"
    "COPY zha_emulated /payload/zha_emulated\n"
    "CMD mkdir -p /homeassistant/custom_components"
    " && rm -rf /homeassistant/custom_components/zha_emulated"
    " && cp -r /payload/zha_emulated /homeassistant/custom_components/"
    ' && echo "zha_emulated copied: restart Home Assistant, then add the integration"\n'
)


@dataclass(frozen=True)
class Emulator:
    """One app: what it is built from and what it needs from its host."""

    slug: str
    name: str
    description: str
    script: Path | None = None
    packages: Path | None = None
    ports: tuple[tuple[int, int], ...] = ()
    environment: tuple[tuple[str, str], ...] = ()
    host_network: bool = False


def _matter_light(slug: str, letter: str, port: int, discriminator: int) -> Emulator:
    return Emulator(
        slug,
        f"Matter virtual light {letter} (dev env)",
        "A matter.js on/off light, commissionable over IP; pairing code in the log",
        script=SOURCES / "matter_device" / "device.mjs",
        packages=SOURCES / "matter_device",
        environment=(
            ("DEVICE_PORT", str(port)),
            ("DEVICE_DISCRIMINATOR", str(discriminator)),
            ("DEVICE_PASSCODE", str(20202020 + (1 if letter == "A" else 2))),
            ("DEVICE_NAME", f"Virtual Light {letter}"),
            ("DEVICE_SERIAL", f"VIRTUAL-{letter}"),
            ("DEVICE_STORAGE", "/data/matter-device"),
        ),
        host_network=True,
    )


_ZWAVE = "A Z-Wave JS server on the mock controller of zwave-js, one switch node"
EMULATORS = (
    Emulator(
        "zwave_mock",
        "Z-Wave mock controller, a device joins on inclusion (dev env)",
        _ZWAVE,
        script=SOURCES / "zwave_mock" / "server.mjs",
        packages=ZWAVE_MOCK,
        ports=((3000, 3000),),
    ),
    Emulator(
        "zwave_mock_b",
        "Z-Wave mock controller B (dev env)",
        _ZWAVE,
        script=ZWAVE_MOCK / "server.mjs",
        packages=ZWAVE_MOCK,
        ports=((3000, 3001),),
    ),
    _matter_light("matter_device", "A", 5550, 3840),
    _matter_light("matter_device_b", "B", 5551, 3584),
    Emulator(
        "otbr_fake",
        "OpenThread Border Router REST API (dev env)",
        "Emulates the border router's REST API for the otbr integration",
        script=SOURCES / "otbr_fake" / "otbr_fake.py",
        ports=((8081, 8081),),
    ),
    Emulator(
        ZHA_INSTALLER,
        "ZHA emulated radio, installer (dev env)",
        "Copies the zha_emulated integration into the config directory",
    ),
)


def pinned(path: Path, pattern: str) -> str:
    """The image a tracked file pins, so the emulators follow the repository's pins."""
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        sys.exit(f"{path} no longer holds the image pin this script reads")
    return match.group(1)


def _config(emulator: Emulator, version: str) -> str:
    lines = [
        f'name: "{emulator.name}"',
        f'version: "{version}"',
        f'slug: "{emulator.slug}"',
        f'description: "{emulator.description}"',
        "arch:\n  - amd64\n  - aarch64",
        "init: false",
        "boot: manual",
        f"startup: {'services' if emulator.script else 'once'}",
    ]
    if emulator.host_network:
        lines.append("host_network: true")
    if emulator.ports:
        lines.append("ports:")
        lines += [f"  {inside}/tcp: {host}" for inside, host in emulator.ports]
    if emulator.environment:
        lines.append("environment:")
        lines += [f'  {key}: "{value}"' for key, value in emulator.environment]
    if emulator.slug == "otbr_fake":
        lines.append("options:\n  dataset: false\nschema:\n  dataset: bool")
    if emulator.script is None:
        lines.append("map:\n  - type: homeassistant_config\n    read_only: false")
    return "\n".join(lines) + "\n"


def _stage_app(app: Path, emulator: Emulator, node: str, python: str) -> None:
    app.mkdir()
    script = emulator.script
    if script is None:
        dockerfile = _INSTALLER.format(image=python)
        shutil.copytree(
            SOURCES / "zha_emulated",
            app / "zha_emulated",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    else:
        shutil.copy(script, app)
        if emulator.packages is None:
            dockerfile = _PYTHON.format(image=python, script=script.name)
        else:
            dockerfile = _NODE.format(image=node, script=script.name)
            for name in ("package.json", "package-lock.json"):
                shutil.copy(emulator.packages / name, app)
    (app / "Dockerfile").write_text(dockerfile)


def stage(staging: Path, version: str = "1.0.0") -> None:
    """Write the app repository into the empty ``staging``."""
    node = pinned(TEST_CONSTANTS, r'^ZWAVE_MOCK_IMAGE = "([^"]+)"')
    python = pinned(REPO_ROOT / "Dockerfile", r"^ARG PYTHON_BASE=(\S+)")
    (staging / "repository.yaml").write_text(
        MARKER + "url: https://github.com/homeassistant-ai/ha-mcp\n"
        "maintainer: dev env\n"
    )
    for emulator in EMULATORS:
        app = staging / emulator.slug
        _stage_app(app, emulator, node, python)
        (app / "config.yaml").write_text(_config(emulator, version))


def main() -> None:
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    version = sys.argv[2] if len(sys.argv) == 3 else "1.0.0"
    # Also a Docker image tag: Supervisor builds each app under its version.
    if not re.fullmatch(r"[0-9A-Za-z][0-9A-Za-z._-]*", version):
        sys.exit(f"{version!r} is not a version (use e.g. 1.0.1)")
    replace_staging(out, REPO_ROOT, MARKER, lambda staging: stage(staging, version))
    print(f"Staged the emulator apps in {out}")


if __name__ == "__main__":
    main()
