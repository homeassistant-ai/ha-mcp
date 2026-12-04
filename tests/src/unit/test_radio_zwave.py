"""``ha_manage_radio`` sending Z-Wave commands to real Home Assistant Core.

Core's own ``zwave_js`` integration answers every ``zwave_js/*`` command. Only the Z-Wave JS server below
zwave-js-server-python is replaced (``_zwave_js``): its driver, controller and
nodes are the library's real models built from the state the server sends, and
``SERVER_ANSWERS`` is what the server answers each command the library sends.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.const import (
    InclusionState,
    InclusionStrategy,
    NodeStatus,
)
from zwave_js_server.model.driver import Driver
from zwave_js_server.model.version import VersionInfo

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_collect import MAX_COLLECTED_EVENTS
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
    "controller.begin_inclusion": {"success": True},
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


async def test_a_device_in_data_reaches_its_node(
    radio: RadioTools, device_id: str
) -> None:
    out = await radio.ha_manage_radio(
        radio="zwave", command="zwave_js/node_status", data={"device_id": device_id}
    )

    assert out["success"] is True
    assert out["result"]["node_id"] == NODE_ID
    assert out["result"]["status"] == NodeStatus.ALIVE
    # The command sends no events and holds no subscription: nothing to report.
    assert not {"events", "warnings"} & set(out)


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


async def test_the_entry_in_data_is_the_one_core_acts_on(
    hass: HomeAssistant, radio: RadioTools, entry: MockConfigEntry
) -> None:
    """With several controllers, data's entry_id picks the one Core acts on;
    the tool names no entry of its own."""
    other = MockConfigEntry(domain="zwave_js", title="Second controller")
    other.add_to_hass(hass)

    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(
            radio="zwave",
            command="zwave_js/network_status",
            data={"entry_id": other.entry_id},
        )

    body = error_body(exc)
    assert f"Config entry {other.entry_id} not loaded" in body["error"]["message"]
    assert "entry_id" not in body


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
    assert "'zwave_js/...', 'zwave_js.<service>'" in error_of(exc)["message"]
    sent.assert_not_awaited()


async def test_a_backup_returns_its_progress_and_data_as_events(
    radio: RadioTools, entry: MockConfigEntry, server: MagicMock
) -> None:
    """Core sends the progress and then the backup as events, all before its
    answer, so they come back without listen and without a warning."""
    answer = server.async_send_command.side_effect
    progress = {"event": "nvm backup progress", "bytesRead": 1, "total": 2}

    async def backup(message: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if message["command"] != "controller.backup_nvm_raw":
            return await answer(message, *args, **kwargs)
        server.driver.controller.emit("nvm backup progress", dict(progress))
        return {"nvmData": "AAEC"}

    server.async_send_command.side_effect = backup

    out = await radio.ha_manage_radio(
        radio="zwave", command="zwave_js/backup_nvm", data={"entry_id": entry.entry_id}
    )

    assert out["events"] == [progress, {"event": "finished", "data": "AAEC"}]
    assert "warnings" not in out


async def test_without_a_loaded_entry_the_listing_says_why(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Z-Wave JS registers its commands only once an entry has loaded."""
    assert await async_setup_component(hass, "config", {})
    ignored = MockConfigEntry(domain="zwave_js", source="ignore")
    ignored.add_to_hass(hass)

    out = await RadioTools(component_core_client).ha_manage_radio(radio="zwave")

    [row] = out["entries"]["zwave_js"]
    assert (row["entry_id"], row["state"], row["source"]) == (
        ignored.entry_id,
        "not_loaded",
        "ignore",
    )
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
    radio: RadioTools, entry: MockConfigEntry, server: MagicMock
) -> None:
    """Core registers the subscription, then refuses a DSK without S2: the
    listeners it put on the controller are gone once the call returns."""
    controller = server.driver.controller
    listening: Counter[str] = Counter()
    registered: set[str] = set()
    core_on = controller.on

    def on(event_name: str, callback: Callable[[dict], None]) -> Callable[[], None]:
        unsubscribe = core_on(event_name, callback)
        listening[event_name] += 1
        registered.add(event_name)

        def release() -> None:
            listening[event_name] -= 1
            unsubscribe()

        return release

    with patch.object(controller, "on", on), pytest.raises(ToolError):
        await radio.ha_manage_radio(
            radio="zwave",
            command="zwave_js/add_node",
            data={"entry_id": entry.entry_id, "dsk": "12345-12345"},
        )

    assert "inclusion started" in registered
    assert +listening == Counter()


@pytest.mark.parametrize(
    ("credential", "hinted"),
    [
        ({}, True),
        (
            {
                "inclusion_strategy": InclusionStrategy.SECURITY_S2,
                "planned_provisioning_entry": {
                    "dsk": "12345-12345-12345-12345-12345-12345-12345-12345",
                    "securityClasses": [1],
                },
            },
            False,
        ),
    ],
    ids=["prompts", "pre_shared"],
)
async def test_an_inclusion_says_how_its_s2_prompts_are_answered(
    radio: RadioTools,
    entry: MockConfigEntry,
    credential: dict[str, Any],
    hinted: bool,
) -> None:
    """The prompts come as events after the answer; a pre-shared credential
    in the data needs none, so it gets no hint."""
    out = await radio.ha_manage_radio(
        radio="zwave",
        command="zwave_js/add_node",
        data={"entry_id": entry.entry_id, **credential},
    )

    assert out["result"] is True
    assert "pass listen=<seconds>" in out["warnings"][0]
    assert any("grant_security_classes" in w for w in out["warnings"]) is hinted


async def test_events_past_the_cap_are_dropped_oldest_first(
    radio: RadioTools, entry: MockConfigEntry, server: MagicMock
) -> None:
    """A backup's progress events past the cap: the newest come back, and a
    warning counts the rest."""
    answer = server.async_send_command.side_effect
    sent = MAX_COLLECTED_EVENTS + 3

    async def backup(message: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if message["command"] != "controller.backup_nvm_raw":
            return await answer(message, *args, **kwargs)
        for read in range(sent):
            server.driver.controller.emit(
                "nvm backup progress",
                {"event": "nvm backup progress", "bytesRead": read, "total": sent},
            )
        return {"nvmData": "AAEC"}

    server.async_send_command.side_effect = backup

    out = await radio.ha_manage_radio(
        radio="zwave", command="zwave_js/backup_nvm", data={"entry_id": entry.entry_id}
    )

    assert len(out["events"]) == MAX_COLLECTED_EVENTS
    assert out["events"][-1] == {"event": "finished", "data": "AAEC"}
    assert out["warnings"] == [
        f"4 earlier events were dropped; the newest {MAX_COLLECTED_EVENTS} are kept"
    ]
