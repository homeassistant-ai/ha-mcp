"""``ha_manage_radio`` sending Matter commands, and ``ha_get_device`` when the
Matter diagnostics get no answer, on real Home Assistant Core.

Core's own ``matter`` integration answers every ``matter/*`` command, on the
Matter server client Core's own tests replace (``_matter_radio_core.py``): a
test reads back what the server was asked and gives the server's answers.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.components.websocket_api.const import ERR_HOME_ASSISTANT_ERROR
from homeassistant.core import HomeAssistant
from matter_server.client.models.node import MatterNode
from matter_server.common.models import MatterNodeData

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client import websocket_client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_radio import RadioTools
from ha_mcp.tools.tools_registry import RegistryTools

from .._client_spies import sent_messages
from .._command_faults import dropped_on, pooled_socket, registry_lookup_failing
from .._device_lookup_core import set_up_device_lookup
from .._tool_errors import error_body, error_of, rejected_call_body
from ._matter_radio_core import (
    LOCK_ATTRIBUTES,
    matter_server_client,
    set_up_matter,
)


@pytest.fixture
def matter_server() -> Iterator[MagicMock]:
    with matter_server_client() as client:
        yield client


@pytest.fixture
async def config(hass: HomeAssistant) -> None:
    """Core's ``config`` commands and what else a device lookup reads."""
    await set_up_device_lookup(hass)


@pytest.fixture
async def device_id(hass: HomeAssistant, config: None, matter_server: MagicMock) -> str:
    """The device Core's ``matter`` integration registers for the node."""
    return await set_up_matter(hass)


@pytest.fixture
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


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


async def test_removing_a_fabric_is_refused(
    component_core_client: HomeAssistantClient,
    matter_server: MagicMock,
    device_id: str,
) -> None:
    """It unpairs the device for good, so it stays the user's to do in the UI."""
    radio = RadioTools(component_core_client)

    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter",
            command="matter/remove_matter_fabric",
            data={"device_id": device_id, "fabric_index": 2},
            confirm=True,
        )

    body = error_body(exc)
    assert "Manage fabrics" in body["error"]["suggestion"]
    assert body["parameter"] == "command"
    matter_server.remove_matter_fabric.assert_not_awaited()
    listed = (await radio.ha_manage_radio(radio="matter"))["commands"]["matter"]
    names = {row["command"] for row in listed}
    assert "matter/commission" in names
    assert "matter/remove_matter_fabric" not in names


async def test_a_device_core_does_not_know_is_cores_error(
    radio: RadioTools, device_id: str
) -> None:
    """Core looks the device up, names the one it does not know, and its
    ``node_not_found`` is a not-found error."""
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter",
            command="matter/node_diagnostics",
            data={"device_id": "no-such-device"},
        )

    error = error_of(exc)
    assert error["code"] == "RESOURCE_NOT_FOUND"
    assert "no-such-device" in error["message"]
    # The radio's listing names commands, not devices.
    assert "suggestion" not in error


async def test_a_read_that_gets_no_answer_is_safe_to_retry(
    radio: RadioTools,
    matter_server: MagicMock,
    device_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The device does not answer the diagnostics read in time: nothing was
    changed, so the error says a retry is safe."""
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0.1)
    answer = asyncio.Event()

    async def unanswered(**_: Any) -> None:
        await answer.wait()

    matter_server.node_diagnostics.side_effect = unanswered
    try:
        with pytest.raises(ToolError) as exc:
            await radio.ha_manage_radio(
                radio="matter",
                command="matter/node_diagnostics",
                data={"device_id": device_id},
            )
    finally:
        answer.set()

    body = error_body(exc)
    assert body["error"]["code"] == "TIMEOUT_OPERATION"
    assert "nothing changed" in body["error"]["message"]
    assert "status" not in body


async def test_a_write_that_gets_no_answer_may_have_been_applied(
    radio: RadioTools,
    matter_server: MagicMock,
    device_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The control for the test above: a write without an answer is unverified."""
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0.1)
    answer = asyncio.Event()

    async def unanswered(**_: Any) -> None:
        await answer.wait()

    matter_server.open_commissioning_window.side_effect = unanswered
    try:
        with pytest.raises(ToolError) as exc:
            await radio.ha_manage_radio(
                radio="matter",
                command="matter/open_commissioning_window",
                data={"device_id": device_id},
            )
    finally:
        answer.set()

    body = error_body(exc)
    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    assert body["status"] == "applied_but_unverified"
    assert any("timeout=<seconds>" in s for s in body["error"]["suggestions"])


@pytest.fixture
def slow_commissioning(
    matter_server: MagicMock, device_id: str, monkeypatch: pytest.MonkeyPatch
) -> MagicMock:
    """Core answers matter/commission only once the device is commissioned,
    here after 0.3 s, past a default wait cut to 0.1 s (matter set up)."""
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0.1)

    async def commission(*_: Any, **__: Any) -> MatterNodeData:
        await asyncio.sleep(0.3)
        node: MatterNode = matter_server.get_node.return_value
        return node.node_data

    matter_server.commission_with_code.side_effect = commission
    return matter_server


async def test_a_commissioning_past_the_default_wait_is_unverified(
    radio: RadioTools, slow_commissioning: MagicMock
) -> None:
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="matter", command="matter/commission", data={"code": "MT:Y.K90"}
        )

    assert error_body(exc)["status"] == "applied_but_unverified"
    slow_commissioning.commission_with_code.assert_awaited_once()


async def test_a_commissioning_with_a_longer_timeout_gets_its_answer(
    radio: RadioTools, slow_commissioning: MagicMock
) -> None:
    out = await radio.ha_manage_radio(
        radio="matter",
        command="matter/commission",
        data={"code": "MT:Y.K90"},
        timeout=1.0,
    )

    assert out["success"] is True
    slow_commissioning.commission_with_code.assert_awaited_once()


async def test_a_refused_admin_command_says_so(
    read_only_client: HomeAssistantClient, device_id: str
) -> None:
    with pytest.raises(ToolError) as exc:
        await RadioTools(read_only_client).ha_manage_radio(
            radio="matter",
            command="matter/open_commissioning_window",
            data={"device_id": device_id},
        )

    assert error_body(exc)["error"]["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"


async def test_an_unreachable_home_assistant_is_a_connection_failure(
    unreachable_client: HomeAssistantClient,
) -> None:
    """When Home Assistant cannot be reached nothing was sent (#1832)."""
    with pytest.raises(ToolError) as exc:
        await RadioTools(unreachable_client).ha_manage_radio(
            radio="matter",
            command="matter/node_diagnostics",
            data={"device_id": "a-device"},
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
    ("thread", "thread/delete_dataset"),
    ("thread", "otbr/create_network"),
    ("thread", "otbr/set_channel"),
    ("thread", "otbr/set_network"),
    ("zigbee", "zha.remove"),
    ("zigbee", "zha.set_zigbee_cluster_attribute"),
    ("zigbee", "zha.issue_zigbee_cluster_command"),
    ("zigbee", "zha.issue_zigbee_group_command"),
]


#: The module each radio integration registers its WebSocket commands in.
_CORE_API = {
    "zwave_js": "api",
    "zha": "websocket_api",
    "matter": "api",
    "thread": "websocket_api",
    "otbr": "websocket_api",
}


@pytest.mark.parametrize(
    "command",
    [*(command for _, command in _DESTRUCTIVE), "matter/remove_matter_fabric"],
)
def test_each_gated_command_is_one_core_registers(command: str) -> None:
    """A misspelled or renamed name would let the command run unconfirmed, or a
    refused one run at all."""
    if "." in command:
        domain, service = command.split(".", 1)
        package = importlib.import_module(f"homeassistant.components.{domain}")
        services = Path(inspect.getfile(package)).with_name("services.yaml")
        assert f"\n{service}:" in services.read_text()
        return
    domain = command.split("/", 1)[0]
    module = importlib.import_module(
        f"homeassistant.components.{domain}.{_CORE_API[domain]}"
    )

    assert f'"{command}"' in inspect.getsource(module)


@pytest.mark.parametrize(("radio_name", "command"), _DESTRUCTIVE)
async def test_a_destructive_command_without_confirm_is_not_sent(
    core_client: HomeAssistantClient, radio: RadioTools, radio_name: str, command: str
) -> None:
    """Nothing reaches Core without confirm."""
    with sent_messages(core_client) as sent, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio=radio_name, command=command, data={"entry_id": "an-entry"}
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "confirm=True" in error_of(exc)["message"]
    sent.assert_not_called()


async def test_a_service_that_only_returns_data_is_asked_for_it(
    hass: HomeAssistant, radio: RadioTools, config: None
) -> None:
    """Core refuses matter.get_lock_info unless the call asks for its response."""
    with matter_server_client(LOCK_ATTRIBUTES):
        await set_up_matter(hass)
        (lock,) = hass.states.async_entity_ids("lock")

        out = await radio.ha_manage_radio(
            radio="matter", command="matter.get_lock_info", data={"entity_id": lock}
        )

    assert out["result"]["response"][lock]["supports_user_management"] is False


async def test_a_service_is_not_called_when_core_refuses_its_description(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    radio: RadioTools,
    config: None,
) -> None:
    """Without the description the call would go out as one that returns
    nothing, and Core would refuse it for a reason of its own."""
    with matter_server_client(LOCK_ATTRIBUTES):
        await set_up_matter(hass)
        (lock,) = hass.states.async_entity_ids("lock")

        with (
            registry_lookup_failing(hass, "get_services"),
            sent_messages(core_client) as sent,
        ):
            body = await rejected_call_body(
                radio.ha_manage_radio(
                    radio="matter",
                    command="matter.get_lock_info",
                    data={"entity_id": lock},
                )
            )

    assert body["ha_error_code"] == ERR_HOME_ASSISTANT_ERROR
    assert "get_services" in body["error"]["message"]
    assert "call_service" not in [c.args[0]["type"] for c in sent.await_args_list]
