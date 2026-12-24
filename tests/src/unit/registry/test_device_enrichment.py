"""Radio enrichment of a single ``ha_get_device`` lookup.

A Z-Wave JS device's node id comes from its identifier, a ZHA device's IEEE
address likewise, and each is used to read the radio's own status. Core's
real ``zwave_js`` and ``zha`` integrations answer those reads, set up as Core's
own tests set them up; only the hardware below each library is replaced:

- Z-Wave JS: the connection to the Z-Wave JS server
  (``homeassistant.components.zwave_js.ZwaveClient``) is a mock whose driver,
  controller and node are zwave-js-server-python's real models, built from the
  node state the server would send.
- ZHA: the radio is a zigpy ``ControllerApplication`` whose serial I/O does
  nothing, handed to ZHA where bellows would open the EZSP stick; the device
  and its link quality are zigpy's own device objects.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.const import NodeStatus

from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ha_mcp.tools import tools_registry
from ha_mcp.tools.core_refusals import failure_text
from ha_mcp.tools.tools_registry import RegistryTools

from .._client_spies import sent_messages
from .._device_lookup_core import set_up_device_lookup
from .._zha_core import IEEE, RadioWithoutHardware, set_up_zha
from .._zha_core import zigbee_network as build_zigbee_network
from .._zwave_js import (
    HOME_ID,
    NODE_ID,
    node_state,
    set_up_zwave_js,
    zwave_js_server_connection,
)


@pytest.fixture(autouse=True)
async def _registry_commands(hass: HomeAssistant) -> None:
    """Core's commands that serve the device lookup's reads."""
    await set_up_device_lookup(hass)


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> RegistryTools:
    return RegistryTools(core_client)


def _device(hass: HomeAssistant, domain: str, identifier: str) -> dr.DeviceEntry:
    """A device in Core's registry, owned by a new config entry of ``domain``;
    a ZHA one carries its IEEE as its ``zigbee`` connection, as ZHA registers
    it."""
    entry = MockConfigEntry(domain=domain)
    entry.add_to_hass(hass)
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(domain, identifier)},
        connections={(dr.CONNECTION_ZIGBEE, identifier)} if domain == "zha" else set(),
    )


@pytest.fixture
def zwave_js_server() -> Iterator[MagicMock]:
    """The Z-Wave JS server connection, holding node 5 with no values."""
    with zwave_js_server_connection(node_state([])) as client:
        yield client


@pytest.fixture
async def zwave_js(hass: HomeAssistant, zwave_js_server: MagicMock) -> MockConfigEntry:
    """Core's ``zwave_js`` integration, connected to ``zwave_js_server``."""
    return await set_up_zwave_js(hass)


async def test_zwave_node_id_and_status_come_from_the_identifier(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: RegistryTools,
    zwave_js: MockConfigEntry,
) -> None:
    """``{home_id}-{node_id}`` names node 5, whose status is read for the
    device Core registers for it."""
    dev = dr.async_get(hass).async_get_device_by_identifier(
        ("zwave_js", f"{HOME_ID}-{NODE_ID}"), zwave_js.entry_id
    )
    assert dev is not None

    with sent_messages(core_client) as spy:
        result = await tools.ha_get_device(device_id=dev.id)

    assert result["success"] is True
    device = result["device"]
    assert device["integration_type"] == "zwave_js"
    assert device["node_id"] == NODE_ID
    # Z-Wave JS's whole reply, including fields such as ``ready``.
    assert device["node_status"]["node_id"] == NODE_ID
    assert device["node_status"]["status"] == NodeStatus.ALIVE
    assert device["node_status"]["ready"] is True
    assert {"type": "zwave_js/node_status", "device_id": dev.id} in [
        call.args[0] for call in spy.call_args_list
    ]
    assert "warnings" not in result


async def test_the_device_a_replaced_node_leaves_behind_gets_cores_answer(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: RegistryTools,
    zwave_js: MockConfigEntry,
) -> None:
    """Such a device keeps only the hardware identifier. Core up to 2026.12.2
    resolves it to the node now at that id; Core 2026.12.3 answers that it has
    no node. Whichever Core answers is what the device shows."""
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=zwave_js.entry_id,
        identifiers={("zwave_js", f"{HOME_ID}-{NODE_ID}-134:3:100")},
    )
    refusal: HomeAssistantCommandError | None = None
    try:
        core = await core_client.run_ws_command(
            {"type": "zwave_js/node_status", "device_id": dev.id}
        )
    except HomeAssistantCommandError as err:
        refusal = err

    result = await tools.ha_get_device(device_id=dev.id)

    device = result["device"]
    assert device["integration_type"] == "zwave_js"
    if refusal is None:
        assert device["node_id"] == NODE_ID
        assert device["node_status"] == core
        assert "warnings" not in result
    else:
        assert device.keys().isdisjoint({"node_id", "node_status"})
        assert result["warnings"] == [
            f"Z-Wave node status unavailable: {failure_text(refusal)}"
        ]


# A SmartStart DSK: eight dash-separated five-digit blocks, as on a QR code.
_DSK = "34673-15546-46480-39591-32400-22155-07715-45994"


async def test_pre_provisioned_zwave_device_gets_no_node_id(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: RegistryTools,
    zwave_js: MockConfigEntry,
) -> None:
    """A SmartStart device provisioned with a name but not yet included has no
    node: Core names it ``provision_<dsk>`` and its status read refuses. A
    block of the DSK must not be reported as its node id."""
    await core_client.run_ws_command(
        {
            "type": "zwave_js/provision_smart_start_node",
            "entry_id": zwave_js.entry_id,
            "qr_provisioning_information": {
                "version": 1,
                "securityClasses": [0],
                "dsk": _DSK,
                "genericDeviceClass": 1,
                "specificDeviceClass": 1,
                "installerIconType": 1,
                "manufacturerId": 1,
                "productType": 1,
                "productId": 1,
                "applicationVersion": "1.0",
            },
            "device_name": "Porch sensor",
        }
    )
    dev = dr.async_get(hass).async_get_device_by_identifier(
        ("zwave_js", f"provision_{_DSK}"), zwave_js.entry_id
    )
    assert dev is not None
    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(
            {"type": "zwave_js/node_status", "device_id": dev.id}
        )

    result = await tools.ha_get_device(device_id=dev.id)

    device = result["device"]
    assert device["integration_type"] == "zwave_js"
    assert "node_id" not in device
    assert "node_status" not in device
    assert result["warnings"] == [
        f"Z-Wave node status unavailable: {failure_text(refused.value)}"
    ]


@pytest.fixture
def zigbee_network() -> RadioWithoutHardware:
    return build_zigbee_network()


@pytest.fixture
async def zha(
    hass: HomeAssistant, zigbee_network: RadioWithoutHardware
) -> MockConfigEntry:
    return await set_up_zha(hass, zigbee_network)


async def test_zha_device_gets_ieee_address_and_zhas_own_record(
    hass: HomeAssistant, tools: RegistryTools, zha: MockConfigEntry
) -> None:
    """The device carries ZHA's whole record of it, not only its link quality:
    the network address and power source are there too."""
    dev = dr.async_get(hass).async_get_device_by_identifier(("zha", IEEE), zha.entry_id)
    assert dev is not None

    result = await tools.ha_get_device(device_id=dev.id)

    device = result["device"]
    assert device["integration_type"] == "zha"
    assert device["ieee_address"] == IEEE
    record = device["zha_device"]
    assert (record["ieee"], record["lqi"], record["rssi"]) == (IEEE, 200, -45)
    assert {"nwk", "power_source", "available"} <= set(record)
    # A radio read that succeeded leaves the answer without warnings.
    assert "warnings" not in result


@pytest.mark.parametrize(
    ("domain", "identifier", "reader", "command", "kept", "absent", "warning"),
    [
        (
            "zha",
            IEEE,
            "enrich_zha_metrics",
            "zha/device",
            ("ieee_address", IEEE),
            "zha_device",
            "ZHA device record",
        ),
        (
            "zwave_js",
            f"{HOME_ID}-{NODE_ID}",
            "enrich_zwave_status",
            "zwave_js/node_status",
            ("integration_type", "zwave_js"),
            "node_status",
            "Z-Wave node status",
        ),
    ],
    ids=["zha", "zwave_js"],
)
async def test_unanswered_radio_read_still_returns_the_device(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tools: RegistryTools,
    domain: str,
    identifier: str,
    reader: str,
    command: str,
    kept: tuple[str, str],
    absent: str,
    warning: str,
) -> None:
    """A radio read that gets no answer does not fail the lookup: the device
    comes back without the radio fields, the identifier parsing intact, and a
    warning names the skipped read.

    The client gets no answer only while the radio read runs; the lookup's
    other reads are Core's.
    """
    unanswered: list[AsyncMock] = []
    read = getattr(tools_registry, reader)

    async def read_without_answer(client: HomeAssistantClient, *args: Any) -> None:
        with patch.object(
            client,
            "run_ws_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("Connection lost")),
        ) as no_answer:
            unanswered.append(no_answer)
            await read(client, *args)

    monkeypatch.setattr(tools_registry, reader, read_without_answer)
    dev = _device(hass, domain, identifier)

    result = await tools.ha_get_device(device_id=dev.id)

    assert result["success"] is True
    device = result["device"]
    assert absent not in device
    assert device[kept[0]] == kept[1]
    assert [
        call.args[0]["type"] for mock in unanswered for call in mock.await_args_list
    ] == [command]
    assert f"{warning} unavailable: Connection lost" in result["warnings"]
