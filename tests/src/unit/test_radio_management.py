"""``ha_manage_radio`` sending Matter commands, and the Matter diagnostics
``ha_get_device`` adds, on real Home Assistant Core.

Core's own ``matter`` integration answers every ``matter/*`` command, on the
Matter server client Core's own tests replace (``_matter_radio_core.py``): a
test reads back what the server was asked and gives the server's answers.
"""

from __future__ import annotations

import importlib
import inspect
from collections.abc import Iterator
from unittest.mock import MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_radio import RadioTools
from ha_mcp.tools.tools_registry import RegistryTools

from ._client_spies import sent_messages
from ._command_faults import dropped_on, pooled_socket
from ._matter_radio_core import (
    HOME_ASSISTANT_FABRIC,
    NODE_ID,
    OTHER_CONTROLLER_FABRIC,
    matter_server_client,
    set_up_matter,
)
from ._tool_errors import error_body, error_of


@pytest.fixture
def matter_server() -> Iterator[MagicMock]:
    with matter_server_client() as client:
        client.check_node_update.return_value = None
        yield client


@pytest.fixture
async def config(hass: HomeAssistant) -> None:
    """Core's ``config`` commands: config entries and the registries."""
    assert await async_setup_component(hass, "config", {})


@pytest.fixture
async def device_id(hass: HomeAssistant, config: None, matter_server: MagicMock) -> str:
    """The device Core's ``matter`` integration registers for the node."""
    return await set_up_matter(hass)


@pytest.fixture
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


async def test_matter_device_gets_its_node_diagnostics(
    core_client: HomeAssistantClient, device_id: str
) -> None:
    """``ha_get_device`` adds the node's diagnostics, its IP addresses under
    their correct name although the server spells the field ``ip_adresses``."""
    result = await RegistryTools(core_client).ha_get_device(device_id=device_id)

    device = result["device"]
    assert device["integration_type"] == "matter"
    diagnostics = device["node_diagnostics"]
    assert (diagnostics["network_type"], diagnostics["available"]) == ("thread", True)
    assert diagnostics["active_fabric_index"] == HOME_ASSISTANT_FABRIC
    assert diagnostics["ip_addresses"] == ["fe80::1"]


async def test_matter_device_whose_diagnostics_get_no_answer_still_comes_back(
    hass: HomeAssistant, core_client: HomeAssistantClient, device_id: str
) -> None:
    """The connection drops as the diagnostics are read: the device comes back
    without them, and a warning names the skipped read."""
    socket = await pooled_socket(core_client)

    with dropped_on(hass, "matter/node_diagnostics", socket):
        result = await RegistryTools(core_client).ha_get_device(device_id=device_id)

    assert result["success"] is True
    assert result["device"]["id"] == device_id
    assert "node_diagnostics" not in result["device"]
    assert [warning.split(":")[0] for warning in result["warnings"]] == [
        "Matter node diagnostics unavailable"
    ]


async def test_a_device_target_reaches_its_node(
    radio: RadioTools, matter_server: MagicMock, device_id: str
) -> None:
    out = await radio.ha_manage_radio(
        radio="matter", command="matter/node_diagnostics", device_id=device_id
    )

    assert (out["success"], out["radio"]) == (True, "matter")
    assert out["result"]["node_id"] == NODE_ID
    assert out["result"]["network_type"] == "thread"
    matter_server.node_diagnostics.assert_awaited_once_with(node_id=NODE_ID)


async def test_an_entity_id_targets_its_device(
    core_client: HomeAssistantClient,
    radio: RadioTools,
    matter_server: MagicMock,
    entity_registry: er.EntityRegistry,
    device_id: str,
) -> None:
    """An entity_id is resolved to its device with Core's single-entity read,
    not a dump of the whole registry, and the node is pinged."""
    entity_id = er.async_entries_for_device(entity_registry, device_id)[0].entity_id
    matter_server.ping_node.return_value = {"fe80::1": True}

    with sent_messages(core_client) as spy:
        out = await radio.ha_manage_radio(
            radio="matter", command="matter/ping_node", entity_id=entity_id
        )

    assert out["result"] == {"fe80::1": True}
    sent = [call.args[0] for call in spy.call_args_list]
    assert {"type": "config/entity_registry/get", "entity_id": entity_id} in sent
    assert not [msg for msg in sent if msg["type"] == "config/entity_registry/list"]
    matter_server.ping_node.assert_awaited_once_with(node_id=NODE_ID)


async def test_a_device_id_wins_over_an_entity_id(
    radio: RadioTools, matter_server: MagicMock, device_id: str
) -> None:
    matter_server.ping_node.return_value = {"fe80::1": True}

    await radio.ha_manage_radio(
        radio="matter",
        command="matter/ping_node",
        device_id=device_id,
        entity_id="light.not_in_the_registry",
    )

    matter_server.ping_node.assert_awaited_once_with(node_id=NODE_ID)


async def test_a_fabric_of_another_controller_is_removed(
    radio: RadioTools, matter_server: MagicMock, device_id: str
) -> None:
    out = await radio.ha_manage_radio(
        radio="matter",
        command="matter/remove_matter_fabric",
        device_id=device_id,
        data={"fabric_index": OTHER_CONTROLLER_FABRIC},
        confirm=True,
    )

    assert out["success"] is True
    matter_server.remove_matter_fabric.assert_awaited_once_with(
        node_id=NODE_ID, fabric_index=OTHER_CONTROLLER_FABRIC
    )


async def test_the_data_wins_over_the_device_target(
    radio: RadioTools, device_id: str
) -> None:
    """A device_id in data is sent as given; Core says it does not know it."""
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter",
            command="matter/node_diagnostics",
            device_id=device_id,
            data={"device_id": "no-such-device"},
        )

    assert "no-such-device" in error_of(exc)["message"]


async def test_an_unknown_entity_id_does_not_refuse_a_call_whose_data_names_the_device(
    radio: RadioTools, matter_server: MagicMock, device_id: str
) -> None:
    """data's device_id wins, so an entity_id it overrides is not looked up."""
    await radio.ha_manage_radio(
        radio="matter",
        command="matter/node_diagnostics",
        data={"device_id": device_id},
        entity_id="light.not_in_the_registry",
    )

    matter_server.node_diagnostics.assert_awaited_once_with(node_id=NODE_ID)


async def test_a_refused_admin_command_says_so(
    read_only_client: HomeAssistantClient, device_id: str
) -> None:
    with pytest.raises(ToolError) as exc:
        await RadioTools(read_only_client).ha_manage_radio(
            radio="matter",
            command="matter/open_commissioning_window",
            device_id=device_id,
        )

    assert error_body(exc)["error"]["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"


async def test_an_entity_core_does_not_know_is_not_found(
    core_client: HomeAssistantClient, radio: RadioTools, config: None
) -> None:
    with sent_messages(core_client) as spy, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter", command="matter/node_diagnostics", entity_id="light.ghost"
        )

    error = error_of(exc)
    assert error["code"] == "ENTITY_NOT_FOUND"
    assert "light.ghost" in error["message"]
    assert spy.call_args_list[0].args[0] == {
        "type": "config/entity_registry/get",
        "entity_id": "light.ghost",
    }


async def test_a_lookup_core_refuses_is_not_a_missing_entity(
    radio: RadioTools, config: None
) -> None:
    """Core's schema refuses this id; that says nothing about the entity."""
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter",
            command="matter/node_diagnostics",
            entity_id="not an entity id",
        )

    body = error_body(exc)
    assert body["error"]["code"] != "ENTITY_NOT_FOUND"
    assert body["ha_error_code"] == "invalid_format"


async def test_an_unreachable_home_assistant_is_not_a_missing_entity(
    unreachable_client: HomeAssistantClient,
) -> None:
    """When Home Assistant cannot be reached the entity lookup fails as a
    connection failure, never as an entity that does not exist (#1832)."""
    with pytest.raises(ToolError) as exc:
        await RadioTools(unreachable_client).ha_manage_radio(
            radio="matter", command="matter/node_diagnostics", entity_id="light.real"
        )

    assert error_of(exc)["code"] == "CONNECTION_FAILED"


#: Each destructive command, with the radio it belongs to, spelled out so that
#: dropping one from the tool's list fails here.
_DESTRUCTIVE = [
    ("zwave", "zwave_js/hard_reset_controller"),
    ("zwave", "zwave_js/remove_failed_node"),
    ("zwave", "zwave_js/remove_node"),
    ("zwave", "zwave_js/replace_failed_node"),
    ("zwave", "zwave_js/restore_nvm"),
    ("zwave", "zwave_js/unprovision_smart_start_node"),
    ("zigbee", "zha/devices/unbind"),
    ("zigbee", "zha/group/remove"),
    ("zigbee", "zha/groups/unbind"),
    ("zigbee", "zha/network/backups/restore"),
    ("zigbee", "zha/network/change_channel"),
    ("matter", "matter/remove_matter_fabric"),
    ("thread", "thread/delete_dataset"),
    ("thread", "otbr/create_network"),
    ("thread", "otbr/set_channel"),
    ("thread", "otbr/set_network"),
]


#: The module each radio integration registers its WebSocket commands in.
_CORE_API = {
    "zwave_js": "api",
    "zha": "websocket_api",
    "matter": "api",
    "thread": "websocket_api",
    "otbr": "websocket_api",
}


@pytest.mark.parametrize("command", [command for _, command in _DESTRUCTIVE])
def test_each_confirmed_command_is_one_core_registers(command: str) -> None:
    """A misspelled or renamed name would let the command run unconfirmed."""
    domain = command.split("/", 1)[0]
    module = importlib.import_module(
        f"homeassistant.components.{domain}.{_CORE_API[domain]}"
    )

    assert f'"{command}"' in inspect.getsource(module)


@pytest.mark.parametrize(("radio_name", "command"), _DESTRUCTIVE)
async def test_a_destructive_command_without_confirm_is_not_sent(
    core_client: HomeAssistantClient, radio: RadioTools, radio_name: str, command: str
) -> None:
    """The refusal comes before the target is even looked up."""
    with sent_messages(core_client) as sent, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio=radio_name, command=command, entity_id="light.x"
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "confirm=True" in error_of(exc)["message"]
    sent.assert_not_called()
