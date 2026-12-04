"""A Matter Server and a virtual light, with no radio, for the testcontainer lanes.

``tests/matter_device`` is a matter.js on/off light that is commissioned over
IP; the Matter Server is the image of the Home Assistant Matter Server app.
Matter finds devices through mDNS and talks IPv6, which Docker's default bridge
does not carry, so both containers use ``network_mode="host"`` and see each
other on the runner's own interfaces (Linux only; ``container_only`` tests).
The Home Assistant container stays on the default bridge and reaches the
server's WebSocket through the bridge gateway, which is the host.
"""

from __future__ import annotations

import logging
import re
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import docker
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from tests.test_constants import MATTER_SERVER_IMAGE

from .zwave_mock import pulled_image

logger = logging.getLogger(__name__)

_SOURCE = Path(__file__).resolve().parents[3] / "matter_device"
_RUN = (
    "cp -r /rig /srv/matter && cd /srv/matter "
    "&& npm ci --no-audit --no-fund && exec node device.mjs"
)
# device.mjs logs this once it listens; the code follows on the same line.
_PAIRING_CODE = re.compile(r"manual pairing code: (\d+)")
_SERVER_PORT = 5580
_SERVER_START_SECONDS = 180


@dataclass(frozen=True)
class MatterRig:
    """The two containers, the server URL Home Assistant uses, the light's code."""

    server: DockerContainer
    device: DockerContainer
    url: str
    pairing_code: str

    def stop(self) -> None:
        """Stop both containers; the second stop runs even if the first fails."""
        try:
            self.device.stop()
        finally:
            self.server.stop()


def _bridge_gateway() -> str:
    """The IPv4 address of the host on Docker's default bridge."""
    config = docker.from_env().networks.get("bridge").attrs["IPAM"]["Config"]
    (gateway,) = [c["Gateway"] for c in config if ":" not in c["Gateway"]]
    return str(gateway)


def _wait_for_port(port: int, seconds: float) -> None:
    """Wait until the host-network server accepts connections on localhost."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            socket.create_connection(("127.0.0.1", port), timeout=2).close()
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def _stopped_on_failure(
    containers: list[DockerContainer], start: Callable[[], None]
) -> None:
    try:
        start()
    except BaseException:
        # A start that timed out leaves its container running. A stop that
        # fails as well must not replace the error that says why.
        for container in containers:
            try:
                container.stop()
            except Exception:
                logger.exception("Stopping a Matter container failed")
        raise


def start_matter_rig() -> MatterRig:
    """Start the virtual light and the Matter Server; return them with the URL."""
    device = (
        DockerContainer(pulled_image())
        .with_kwargs(network_mode="host")
        .with_volume_mapping(str(_SOURCE), "/rig", "ro")
        .with_command(["sh", "-c", _RUN])
        # The install happens inside this wait.
        .waiting_for(
            LogMessageWaitStrategy(_PAIRING_CODE.pattern).with_startup_timeout(300)
        )
    )
    server = DockerContainer(MATTER_SERVER_IMAGE).with_kwargs(network_mode="host")

    def start() -> None:
        device.start()
        server.start()
        _wait_for_port(_SERVER_PORT, _SERVER_START_SECONDS)

    _stopped_on_failure([server, device], start)
    stdout, _ = device.get_logs()
    match = _PAIRING_CODE.search(stdout.decode())
    assert match, "device.mjs did not log its pairing code"
    return MatterRig(
        server, device, f"ws://{_bridge_gateway()}:{_SERVER_PORT}/ws", match.group(1)
    )
