"""Core's real ``matter`` integration on one commissioned Matter node.

As Core's own matter tests do, only the Matter server client
(``homeassistant.components.matter.MatterClient``) is replaced: an autospec mock
holding matter-python-client's real ``MatterNode``, built from the attributes
the server reports for the node. Each server command is an ``AsyncMock`` a test
reads back or gives the server's answer.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components import matter
from homeassistant.components.matter.const import DOMAIN as MATTER_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from matter_server.client.models.node import MatterNode
from matter_server.common.const import SCHEMA_VERSION
from matter_server.common.models import MatterNodeData, ServerInfoMessage
from pytest_homeassistant.common import MockConfigEntry

NODE_ID = 1
COMPRESSED_FABRIC_ID = 0xDEADBEEF

# Endpoint 0 of a light: root node device type and basic information, as the
# server reports them.
_ATTRIBUTES = {
    "0/29/0": [{"0": 22, "1": 1}],
    "0/29/1": [29, 40],
    "0/40/1": "Acme",
    "0/40/2": 65521,
    "0/40/3": "Bulb",
    "0/40/4": 32768,
    "0/40/9": 1,
    "0/40/10": "1.0",
}

# Endpoint 1 of a door lock: device type, its clusters, a locked state and
# no optional features (FeatureMap 0, so no user management).
LOCK_ATTRIBUTES = {
    "1/29/0": [{"0": 10, "1": 1}],
    "1/29/1": [29, 257],
    "1/257/0": 1,
    "1/257/65532": 0,
}


@contextmanager
def matter_server_client(
    extra: dict[str, Any] | None = None,
) -> Iterator[MagicMock]:
    """The Matter server client, holding the node with ``_ATTRIBUTES`` and ``extra``."""
    node = MatterNode(
        MatterNodeData(
            node_id=NODE_ID,
            date_commissioned=datetime(2026, 1, 1, tzinfo=UTC),
            last_interview=datetime(2026, 1, 1, tzinfo=UTC),
            interview_version=6,
            available=True,
            attributes={**_ATTRIBUTES, **(extra or {})},
        )
    )
    with patch.object(matter, "MatterClient", autospec=True) as client_class:
        client = client_class.return_value
        stop = asyncio.Event()

        async def start_listening(init_ready: asyncio.Event | None) -> None:
            if init_ready is not None:
                init_ready.set()
            await stop.wait()

        client.connect = AsyncMock()
        client.start_listening = AsyncMock(side_effect=start_listening)
        client.get_nodes.return_value = [node]
        client.get_node.return_value = node
        client.server_info = ServerInfoMessage(
            fabric_id=1,
            compressed_fabric_id=COMPRESSED_FABRIC_ID,
            schema_version=SCHEMA_VERSION,
            min_supported_schema_version=SCHEMA_VERSION,
            sdk_version="2025.1.0",
            wifi_credentials_set=True,
            thread_credentials_set=True,
            bluetooth_enabled=False,
        )
        yield client


async def set_up_matter(hass: HomeAssistant) -> str:
    """Core's ``matter`` integration on the patched server; the node's device id."""
    entry = MockConfigEntry(
        domain=MATTER_DOMAIN, data={"url": "ws://localhost:5580/ws"}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    identifier = f"deviceid_{COMPRESSED_FABRIC_ID:016X}-{NODE_ID:016X}-MatterNodeDevice"
    device = dr.async_get(hass).async_get_device_by_identifier(
        (MATTER_DOMAIN, identifier), entry.entry_id
    )
    assert device is not None
    return device.id
