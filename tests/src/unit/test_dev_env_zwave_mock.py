"""The dev environment's joining Z-Wave mock, driven as Home Assistant drives it.

``.github/dev-ha-env/emulators/zwave_mock/server.mjs`` runs under Node with the
packages pinned in ``tests/zwave_mock`` (the unit job installs them; without
them the tests skip). The test talks to it through zwave-js-server-python, the
client Home Assistant's ``zwave_js`` integration uses, and asserts on what the
driver reports about the device that joins.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import socket
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp
import pytest
from zwave_js_server.client import Client
from zwave_js_server.const import InclusionStrategy, SecurityClass
from zwave_js_server.model.controller import InclusionGrant
from zwave_js_server.model.node import Node

_REPO = Path(__file__).resolve().parents[3]
_SERVER = _REPO / ".github" / "dev-ha-env" / "emulators" / "zwave_mock" / "server.mjs"
_PACKAGES = _REPO / "tests" / "zwave_mock" / "node_modules"
# The PIN of the device that joins: the first five digits of its fixed DSK.
_PIN = "45264"
_READY = b"zwave mock listening"
_NODE_BEFORE = [1, 2]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
async def controller(
    tmp_path: Path, socket_enabled: None, request: pytest.FixtureRequest
) -> AsyncIterator[Client]:
    """The mock with the join profile the test names, and a connected client."""
    if not _PACKAGES.is_dir():
        pytest.skip("run `npm ci` in tests/zwave_mock to install the mock's packages")
    profile = getattr(request, "param", "s2")
    shutil.copy(_SERVER, tmp_path / "server.mjs")
    (tmp_path / "node_modules").symlink_to(_PACKAGES, target_is_directory=True)
    port = _free_port()
    node = await asyncio.create_subprocess_exec(
        os.environ.get("NODE_BINARY", "node"),
        "server.mjs",
        cwd=tmp_path,
        env={
            **os.environ,
            "JOIN_PROFILE": profile,
            "ZWAVE_MOCK_PORT": str(port),
            "ZWAVE_MOCK_CACHE": str(tmp_path / "cache"),
        },
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    assert node.stdout is not None
    try:
        async with asyncio.timeout(120):
            while _READY not in await node.stdout.readline():
                pass
        async with aiohttp.ClientSession() as session:
            client = Client(f"ws://127.0.0.1:{port}", session)
            await client.connect()
            ready = asyncio.Event()
            listening = asyncio.create_task(client.listen(ready))
            await ready.wait()
            assert client.driver is not None
            assert sorted(client.driver.controller.nodes) == _NODE_BEFORE
            try:
                yield client
            finally:
                listening.cancel()
                await asyncio.gather(listening, return_exceptions=True)
                await client.disconnect()
    finally:
        node.terminate()
        await node.wait()


def _joined(client: Client) -> asyncio.Future[Node]:
    """The device the next inclusion adds, once the driver reports it ready."""
    assert client.driver is not None
    joined: asyncio.Future[Node] = asyncio.get_running_loop().create_future()

    def added(event: dict) -> None:
        node: Node = event["node"]
        if node.ready:
            joined.set_result(node)
        else:
            node.on("ready", lambda _: joined.done() or joined.set_result(node))

    client.driver.controller.on("node added", added)
    return joined


async def _include_with_s2(
    client: Client, granted: list[SecurityClass], pin_after: float
) -> Node:
    """Include the S2 device: grant ``granted``, enter the PIN ``pin_after`` s later."""
    assert client.driver is not None
    controller = client.driver.controller
    joined = _joined(client)
    granting = asyncio.Event()
    pin_asked = asyncio.Event()
    client.driver.controller.on("grant security classes", lambda _: granting.set())
    client.driver.controller.on("validate dsk and enter pin", lambda _: pin_asked.set())
    assert await controller.async_begin_inclusion(InclusionStrategy.DEFAULT)
    async with asyncio.timeout(30):
        await granting.wait()
    await controller.async_grant_security_classes(InclusionGrant(granted, False))
    async with asyncio.timeout(30):
        await pin_asked.wait()
    await asyncio.sleep(pin_after)
    await controller.async_validate_dsk_and_enter_pin(_PIN)
    async with asyncio.timeout(60):
        return await joined


async def test_a_pin_typed_after_a_pause_still_includes_the_device_securely(
    controller: Client,
) -> None:
    """A person reads the PIN off the device; the key exchange must wait for it."""
    device = await _include_with_s2(
        controller,
        [SecurityClass.S2_UNAUTHENTICATED, SecurityClass.S2_AUTHENTICATED],
        pin_after=3,
    )

    assert await device.async_get_highest_security_class() is (
        SecurityClass.S2_AUTHENTICATED
    )


async def test_granting_only_some_requested_classes_still_includes_the_device(
    controller: Client,
) -> None:
    """Home Assistant can grant fewer classes than the device asks for."""
    device = await _include_with_s2(
        controller, [SecurityClass.S2_AUTHENTICATED], pin_after=0
    )

    assert await device.async_get_highest_security_class() is (
        SecurityClass.S2_AUTHENTICATED
    )


@pytest.mark.parametrize("controller", ["insecure"], indirect=True)
async def test_an_inclusion_stopped_and_started_again_adds_one_device(
    controller: Client,
) -> None:
    """A device of the stopped inclusion must not join behind the driver's back."""
    assert controller.driver is not None
    nodes = controller.driver.controller
    joined = _joined(controller)
    assert await nodes.async_begin_inclusion(InclusionStrategy.INSECURE)
    await asyncio.sleep(0.25)
    assert await nodes.async_stop_inclusion()
    assert await nodes.async_begin_inclusion(InclusionStrategy.INSECURE)
    async with asyncio.timeout(60):
        await joined
    await asyncio.sleep(3)  # a join left over from the first inclusion lands by now

    assert sorted(nodes.nodes) == [*_NODE_BEFORE, 3]
