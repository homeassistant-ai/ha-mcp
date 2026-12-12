"""``ha_manage_radio`` sending Z-Wave commands to real Home Assistant Core.

Core's own ``zwave_js`` integration answers every ``zwave_js/*`` command. Only the Z-Wave JS server below
zwave-js-server-python is replaced (``_zwave_js``): its driver and controller
are the library's real models built from the state the server sends, and
``SERVER_ANSWERS`` is what the server answers each command the library sends.
Commands to a device run in E2E, on zwave-js's mock controller.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry
from zwave_js_server.const import InclusionState, InclusionStrategy
from zwave_js_server.event import Event
from zwave_js_server.model.version import VersionInfo

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_collect import MAX_COLLECTED_EVENTS
from ha_mcp.tools.tools_radio import RadioTools
from ha_mcp.tools.tools_service import ServiceTools

from .._client_spies import sent_messages
from .._tool_errors import error_body, error_of
from .._zwave_js import HOME_ID, set_up_zwave_js, zwave_js_server_connection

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
def server() -> Iterator[MagicMock]:
    """The Z-Wave JS server: a controller without nodes, answering
    ``SERVER_ANSWERS``."""
    with zwave_js_server_connection(controller=CONTROLLER_STATE) as client:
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
def radio(core_client: HomeAssistantClient) -> RadioTools:
    return RadioTools(core_client)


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


async def test_a_command_holding_no_subscription_comes_back_bare(
    radio: RadioTools, entry: MockConfigEntry
) -> None:
    """Core's result in the tool's reply, with no events, warnings or entry
    the tool adds."""
    out = await radio.ha_manage_radio(
        radio="zwave",
        command="zwave_js/network_status",
        data={"entry_id": entry.entry_id},
    )

    assert out["result"]["controller"]["home_id"] == HOME_ID
    assert not {"events", "warnings", "entry_id"} & set(out)


async def test_a_command_core_does_not_know_points_to_the_listing(
    radio: RadioTools, entry: MockConfigEntry
) -> None:
    with pytest.raises(ToolError) as exc:
        await radio.ha_manage_radio(radio="zwave", command="zwave_js/no_such_command")

    assert error_body(exc)["ha_error_code"] == "unknown_command"
    assert "ha_manage_radio(radio='zwave')" in error_of(exc)["suggestion"]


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
    answer, so they come back without listen. Core keeps the subscription
    after its answer, and the reply says so."""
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
    [held] = out["warnings"]
    assert "zwave_js/backup_nvm still held its subscription after its answer" in held


async def test_ha_call_service_returns_a_backups_events_too(
    core_client: HomeAssistantClient, entry: MockConfigEntry, server: MagicMock
) -> None:
    """The escape hatch sends the same command and returns the events Core
    sent before its answer, the newest past the cap."""
    answer = server.async_send_command.side_effect

    async def backup(message: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if message["command"] != "controller.backup_nvm_raw":
            return await answer(message, *args, **kwargs)
        for read in range(MAX_COLLECTED_EVENTS):
            server.driver.controller.emit(
                "nvm backup progress",
                {"event": "nvm backup progress", "bytesRead": read, "total": 1},
            )
        return {"nvmData": "AAEC"}

    server.async_send_command.side_effect = backup

    out = await ServiceTools(core_client, None).ha_call_service(
        ws_command="zwave_js/backup_nvm", data={"entry_id": entry.entry_id}
    )

    assert len(out["events"]) == MAX_COLLECTED_EVENTS
    assert out["events"][-1] == {"event": "finished", "data": "AAEC"}
    dropped, held = out["warnings"]
    assert dropped.startswith("1 earlier events were dropped")
    assert "still held its subscription" in held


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
    assert out["warnings"] == ["Core has no zwave_js/ commands registered"]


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
    ("event", "hint"),
    [
        (
            {
                "event": "grant security classes",
                "requested": {"securityClasses": [0, 1], "clientSideAuth": False},
            },
            "zwave_js/grant_security_classes",
        ),
        (
            {"event": "validate dsk and enter pin", "dsk": "12345"},
            "zwave_js/validate_dsk_and_enter_pin",
        ),
        ({"event": "inclusion started", "strategy": InclusionStrategy.DEFAULT}, None),
    ],
    ids=["grant_prompt", "dsk_prompt", "other_event"],
)
async def test_an_s2_hint_follows_cores_prompt_event(
    radio: RadioTools,
    entry: MockConfigEntry,
    server: MagicMock,
    event: dict[str, Any],
    hint: str | None,
) -> None:
    """Each of Core's prompts among the collected events brings the hint
    that answers it, and no other; any other event of the inclusion none."""
    answer = server.async_send_command.side_effect

    async def begin(message: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        if message["command"] == "controller.begin_inclusion":
            server.driver.controller.receive_event(
                Event(event["event"], {"source": "controller", **event})
            )
        return await answer(message, *args, **kwargs)

    server.async_send_command.side_effect = begin

    out = await radio.ha_manage_radio(
        radio="zwave",
        command="zwave_js/add_node",
        data={"entry_id": entry.entry_id},
    )

    assert out["result"] is True
    assert [e["event"] for e in out["events"]] == [event["event"]]
    assert "Pass listen=<seconds>" in out["warnings"][0]
    hints = [w for w in out["warnings"] if w.startswith("The device waits")]
    assert len(hints) == (hint is not None)
    assert all(hint in w for w in hints)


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

    # The newest progress events are kept, in order, then the backup itself.
    *progress, finished = out["events"]
    assert [e["bytesRead"] for e in progress] == list(
        range(sent - MAX_COLLECTED_EVENTS + 1, sent)
    )
    assert finished == {"event": "finished", "data": "AAEC"}
    assert out["warnings"][0] == (
        f"4 earlier events were dropped; the newest {MAX_COLLECTED_EVENTS} are kept"
    )
