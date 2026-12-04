"""Stage the radio emulators as an app (add-on) repository a HAOS dev env can install.

A dev environment has no radio. These apps stand in below Home Assistant's own
integrations, the way each one's upstream tests do, so Z-Wave, Zigbee, Matter
and a Thread border router can be driven live with no hardware:

- ``zwave_mock``: a Z-Wave JS server on zwave-js's mock controller (port 3000).
  When inclusion starts, a device joins and runs the S2 key exchange.
- ``zwave_mock_b``: the E2E suite's mock as it is (``tests/zwave_mock``), as a
  second controller (port 3001).
- ``matter_device`` / ``matter_device_b``: matter.js virtual on/off lights,
  commissionable over IP.
- ``otbr_fake``: the OpenThread Border Router's REST API (port 8081).
- ``zha_emulated``: copies the ``zha_emulated`` integration into the config
  directory; it runs Core's ``zha`` on an in-memory zigpy radio.

Push the tree this writes to a branch of your fork and add that branch as an
app repository in the running Home Assistant. See docs/dev-ha-env.md.

usage: stage_emulators_repo.py <out dir> [version]

Stage again with a higher version (default 1.0.0) to offer the apps as an update.
"""

from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

from stage_app_repo import replace_staging

REPO_ROOT = Path(__file__).resolve().parents[2]
EMULATORS = Path(__file__).resolve().parent / "emulators"
ZWAVE_MOCK = REPO_ROOT / "tests" / "zwave_mock"
MARKER = "name: ha-mcp dev env radio emulators\n"

_NODE_APP = """FROM {image}
WORKDIR /srv/app
COPY package.json package-lock.json {script} ./
RUN npm ci --no-audit --no-fund
CMD ["node", "{script}"]
"""
_OTBR_FAKE = """FROM {image}
WORKDIR /srv/otbr
COPY otbr_fake.py ./
CMD ["python3", "-u", "otbr_fake.py"]
"""
_ZHA_INSTALL = (
    "FROM {image}\n"
    "COPY zha_emulated /payload/zha_emulated\n"
    "CMD mkdir -p /homeassistant/custom_components"
    " && rm -rf /homeassistant/custom_components/zha_emulated"
    " && cp -r /payload/zha_emulated /homeassistant/custom_components/"
    ' && echo "zha_emulated copied: restart Home Assistant, then add the integration"\n'
)


def _pinned(path: Path, pattern: str) -> str:
    """The image a tracked file pins, so the apps follow the repository's pins."""
    match = re.search(pattern, path.read_text(encoding="utf-8"), re.MULTILINE)
    if match is None:
        sys.exit(f"{path} no longer holds the image pin this script reads")
    return match.group(1)


def _config(slug: str, name: str, description: str, extra: str) -> str:
    version = sys.argv[2] if len(sys.argv) > 2 else "1.0.0"
    return (
        f'name: "{name}"\nversion: "{version}"\nslug: "{slug}"\n'
        f'description: "{description}"\n'
        "arch:\n  - amd64\n  - aarch64\ninit: false\nboot: manual\n" + extra
    )


def _node_app(app: Path, config: str, script: Path, package: Path, image: str) -> None:
    app.mkdir()
    (app / "config.yaml").write_text(config)
    (app / "Dockerfile").write_text(_NODE_APP.format(image=image, script=script.name))
    shutil.copy(script, app)
    for name in ("package.json", "package-lock.json"):
        shutil.copy(package / name, app)


def _matter_config(slug: str, letter: str, port: int, discriminator: int) -> str:
    return _config(
        slug,
        f"Matter virtual light {letter} (dev env)",
        "A matter.js on/off light, commissionable over IP; pairing code in the log",
        "startup: services\nhost_network: true\nenvironment:\n"
        f'  DEVICE_PORT: "{port}"\n'
        f'  DEVICE_DISCRIMINATOR: "{discriminator}"\n'
        f'  DEVICE_PASSCODE: "{20202020 + (1 if letter == "A" else 2)}"\n'
        f'  DEVICE_NAME: "Virtual Light {letter}"\n'
        f'  DEVICE_SERIAL: "VIRTUAL-{letter}"\n'
        '  DEVICE_STORAGE: "/data/matter-device"\n',
    )


def _stage(staging: Path) -> None:
    """Write the app repository into the empty ``staging``."""
    node = _pinned(
        REPO_ROOT / "tests" / "test_constants.py", r'^ZWAVE_MOCK_IMAGE = "([^"]+)"'
    )
    python = _pinned(REPO_ROOT / "Dockerfile", r"^ARG PYTHON_BASE=(\S+)")
    (staging / "repository.yaml").write_text(
        MARKER + "url: https://github.com/homeassistant-ai/ha-mcp\n"
        "maintainer: dev env\n"
    )
    for slug, name, port, script in (
        (
            "zwave_mock",
            "Z-Wave mock controller, a device joins on inclusion (dev env)",
            3000,
            EMULATORS / "zwave_mock" / "server.mjs",
        ),
        (
            "zwave_mock_b",
            "Z-Wave mock controller B (dev env)",
            3001,
            ZWAVE_MOCK / "server.mjs",
        ),
    ):
        config = _config(
            slug,
            name,
            "A Z-Wave JS server on the mock controller of zwave-js, one switch node",
            f"startup: services\nports:\n  3000/tcp: {port}\n",
        )
        _node_app(staging / slug, config, script, ZWAVE_MOCK, node)
    matter = EMULATORS / "matter_device"
    for slug, letter, port, discriminator in (
        ("matter_device", "A", 5550, 3840),
        ("matter_device_b", "B", 5551, 3584),
    ):
        config = _matter_config(slug, letter, port, discriminator)
        _node_app(staging / slug, config, matter / "device.mjs", matter, node)

    otbr = staging / "otbr_fake"
    otbr.mkdir()
    (otbr / "config.yaml").write_text(
        _config(
            "otbr_fake",
            "OpenThread Border Router REST API (dev env)",
            "Emulates the border router's REST API for the otbr integration",
            "startup: services\nports:\n  8081/tcp: 8081\n"
            "options:\n  dataset: false\nschema:\n  dataset: bool\n",
        )
    )
    (otbr / "Dockerfile").write_text(_OTBR_FAKE.format(image=python))
    shutil.copy(EMULATORS / "otbr_fake" / "otbr_fake.py", otbr)

    zha = staging / "zha_emulated"
    zha.mkdir()
    (zha / "config.yaml").write_text(
        _config(
            "zha_emulated",
            "ZHA emulated radio, installer (dev env)",
            "Copies the zha_emulated integration into the config directory",
            "startup: once\nmap:\n  - type: homeassistant_config\n"
            "    read_only: false\n",
        )
    )
    (zha / "Dockerfile").write_text(_ZHA_INSTALL.format(image=python))
    shutil.copytree(
        EMULATORS / "zha_emulated",
        zha / "zha_emulated",
        ignore=shutil.ignore_patterns("__pycache__"),
    )


def main() -> None:
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    replace_staging(out, MARKER, _stage)
    print(f"Staged the emulator apps in {out}")


if __name__ == "__main__":
    main()
