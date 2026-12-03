"""``ha_manage_radio`` sending Z-Wave commands to real Home Assistant Core.

Core's own ``zwave_js`` integration answers every ``zwave_js/*`` command. Only the Z-Wave JS server below
zwave-js-server-python is replaced (``_zwave_js``): its driver, controller and
nodes are the library's real models built from the state the server sends, and
``SERVER_ANSWERS`` is what the server answers each command the library sends.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.const import (
    InclusionState,
    NodeStatus,
)
from zwave_js_server.model.driver import Driver
from zwave_js_server.model.version import VersionInfo

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import websocket_manager
from ha_mcp.tools.tools_radio import RadioTools

from ._client_spies import sent_messages
from ._tool_errors import error_body, error_of
from ._zwave_js import (
    HOME_ID,
    NODE_ID,
    node_state,
    set_up_zwave_js,
    zwave_js_server_connection,
)

CONTROLLER_STATE = {
    "homeId": HOME_ID,
    "ownNodeId": 1,
    "inclusionState": InclusionState.IDLE,
    "status": 0,
}
SERVER_ANSWERS: dict[str, Any] = {
    "controller.get_state": {"state": CONTROLLER_STATE},
}


@pytest.fixture
def nodes() -> list[dict[str, Any]]:
    """The network's nodes."""
    return [node_state([])]


@pytest.fixture
def server(nodes: list[dict[str, Any]]) -> Iterator[MagicMock]:
    """The Z-Wave JS server, holding ``nodes`` and answering ``SERVER_ANSWERS``."""
    with zwave_js_server_connection(nodes[0]) as client:
        client.driver = Driver(
            client,
            {"controller": CONTROLLER_STATE, "nodes": nodes},
            {"enabled": True, "level": "info", "logToFile": False},
        )
        client.version = VersionInfo(
            driver_version="15.0.0",
            server_version="3.0.0",
            home_id=HOME_ID,
            min_schema_version=0,
            max_schema_version=44,
        )
        client.ws_server_url = "ws://test.org"
        client.server_logging_enabled = False

        async def answer(message: dict[str, Any], *_: Any, **__: Any) -> Any:
            return SERVER_ANSWERS.get(message["command"], {})

        client.async_send_command.side_effect = answer
        yield client


@pytest.fixture
async def entry(hass: HomeAssistant, server: MagicMock) -> MockConfigEntry:
    assert await async_setup_component(hass, "config", {})
    zwave_entry = await set_up_zwave_js(hass)
    server.async_send_command.reset_mock()
    return zwave_entry


@pytest.fixture
def device_id(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    device = dr.async_get(hass).async_get_device_by_identifier(
        ("zwave_js", f"{HOME_ID}-{NODE_ID}"), entry.entry_id
    )
    assert device is not None
    return device.id


@pytest.fixture
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


async def test_a_device_target_reaches_its_node(
    radio: RadioTools, device_id: str
) -> None:
    out = await radio.ha_manage_radio(
        radio="zwave", command="zwave_js/node_status", device_id=device_id
    )

    assert out["success"] is True
    assert out["result"]["node_id"] == NODE_ID
    assert out["result"]["status"] == NodeStatus.ALIVE


async def test_cores_refusal_of_the_data_comes_back(
    radio: RadioTools, entry: MockConfigEntry
) -> None:
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zwave", command="zwave_js/node_status", data={"bogus": 1}
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "bogus" in error_of(exc)["message"]
    assert error_body(exc)["ha_error_code"] == "invalid_format"


async def test_the_entry_in_data_is_the_one_reported(
    hass: HomeAssistant, radio: RadioTools, entry: MockConfigEntry
) -> None:
    """With several controllers, data's entry_id picks the one Core acts on,
    and the tool names that entry, not the first loaded one."""
    other = MockConfigEntry(domain="zwave_js", title="Second controller")
    other.add_to_hass(hass)

    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zwave",
            command="zwave_js/network_status",
            data={"entry_id": other.entry_id},
        )

    assert error_body(exc)["entry_id"] == other.entry_id


async def test_a_command_core_does_not_know_points_to_the_listing(
    radio: RadioTools, entry: MockConfigEntry
) -> None:
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(radio="zwave", command="zwave_js/no_such_command")

    assert error_body(exc)["ha_error_code"] == "unknown_command"
    assert "include_ws_commands=True" in error_of(exc)["suggestion"]


async def test_a_command_of_another_radio_is_not_sent(
    radio: RadioTools, core_client: HomeAssistantClient, entry: MockConfigEntry
) -> None:
    with sent_messages(core_client) as sent, pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(radio="zwave", command="zha/devices/permit")

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "'zwave_js/'" in error_of(exc)["message"]
    sent.assert_not_awaited()


async def test_a_backup_answering_through_events_is_not_sent(
    radio: RadioTools, entry: MockConfigEntry, server: MagicMock
) -> None:
    """Core sends the backup as an event before its answer, which the bridge
    would drop and report as success."""
    with pytest.raises(ToolError):
        await radio.ha_manage_radio(
            radio="zwave",
            command="zwave_js/backup_nvm",
            data={"entry_id": entry.entry_id},
        )

    server.async_send_command.assert_not_called()


async def test_without_a_loaded_entry_the_listing_says_why(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Z-Wave JS registers its commands only once an entry has loaded."""
    assert await async_setup_component(hass, "config", {})
    ignored = MockConfigEntry(domain="zwave_js", source="ignore")
    ignored.add_to_hass(hass)

    out = await RadioTools(component_core_client).ha_manage_radio(radio="zwave")

    assert out["entries"] == {
        "zwave_js": [
            {
                "entry_id": ignored.entry_id,
                "title": ignored.title,
                "state": "not_loaded",
            }
        ]
    }
    assert out["commands"] == {"zwave_js": []}
    assert out["warnings"] == ["zwave_js has no commands: no config entry is loaded"]


async def test_the_listing_gives_the_radios_commands_and_their_warnings(
    entry: MockConfigEntry, component_core_client: HomeAssistantClient
) -> None:
    out = await RadioTools(component_core_client).ha_manage_radio(radio="zwave")

    rows = out["commands"]["zwave_js"]
    assert "zwave_js/node_status" in [row["command"] for row in rows]
    assert any("cannot be described" in w for w in out["warnings"])


async def test_a_refused_inclusion_still_releases_its_subscription(
    radio: RadioTools, entry: MockConfigEntry, core_client: HomeAssistantClient
) -> None:
    """Core registers the subscription, then refuses a DSK without S2."""
    socket = await websocket_manager.get_client(
        url=core_client.base_url, token=core_client.token, verify_ssl=False
    )
    with (
        patch.object(
            socket, "release_subscription", wraps=socket.release_subscription
        ) as release,
        pytest.raises(ToolError),
    ):
        await radio.ha_manage_radio(
            radio="zwave",
            command="zwave_js/add_node",
            data={"entry_id": entry.entry_id, "dsk": "12345-12345"},
        )

    release.assert_awaited_once()
