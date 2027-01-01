"""``ha_call_service`` through the component's ``call_action``, or Core's REST API.

Every call of an installation with the component is one frame, which Core's own
tool runs. Without it a single call is one REST POST followed by the
state-change wait. A frame that was sent but never answered is never sent
again (at most once).

The lights and the number are devices below Core's own ``light`` and
``number`` integrations (``_switched_states``); the services, states and events
are Core's.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.auth.models import User
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client import websocket_client
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from ha_mcp.tools import service_calls, tools_service
from ha_mcp.tools.component_api import INFO_COMMAND, get_component_caps, invalidate_caps
from ha_mcp.tools.service_calls import WS_CALL_ACTION
from ha_mcp.tools.tools_service import ServiceTools
from ha_mcp.tools.ws_waiters import wait_for_state_change

from ._command_faults import dropped_on, pooled_socket, received
from ._component_frames import BOTH_SETTINGS
from ._switched_states import UNAVAILABLE, Devices, set_up_call_action, set_up_devices
from ._tool_errors import error_of, rejected_call_body

UNVERIFIED = "state change could not be verified"


@pytest.fixture(autouse=True)
def _short_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A target that never confirms gives up quickly; one that does confirms at once."""
    monkeypatch.setattr(tools_service, "CONFIRMATION_TIMEOUT_S", 0.5)


@pytest.fixture(autouse=True)
async def _call_action(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)


@pytest.fixture
async def devices(hass: HomeAssistant) -> Devices:
    return await set_up_devices(
        hass, {"light.a": "off", "light.b": "off", "number.a": "0"}
    )


async def _unavailable_lamp(hass: HomeAssistant, behaviour: str = "follow") -> None:
    """``light.a`` out of Core's reach, doing ``behaviour`` when a call names it."""
    devices = await set_up_devices(hass, {"light.a": UNAVAILABLE})
    devices.behaviour["light.a"] = behaviour


def _tools(client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(client)


@contextmanager
def _rest(client: HomeAssistantClient) -> Iterator[tuple[AsyncMock, AsyncMock]]:
    """Spies on the legacy REST POST and the REST state reads."""
    with (
        patch.object(
            client, "call_service_over_rest", wraps=client.call_service_over_rest
        ) as post,
        patch.object(client, "get_entity_state", wraps=client.get_entity_state) as read,
    ):
        yield post, read


def _warnings(resp: dict[str, Any]) -> list[str]:
    return list(resp.get("warnings", []))


# --- the component serves the call ------------------------------------------------


@pytest.mark.usefixtures("devices")
async def test_a_call_is_one_frame_with_the_state_it_ended_in(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with (
        received(hass, WS_CALL_ACTION) as seen,
        _rest(component_core_client) as (post, read),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light",
            service="turn_on",
            entity_id="light.a",
            data={"brightness": 255},
        )

    assert (resp["success"], resp["verified_state"]) == (True, "on")
    assert not {"partial", "service_response", "warnings"} & resp.keys()
    (record,) = resp["result"]
    assert (record["entity_id"], record["state"]) == ("light.a", "on")
    assert record["attributes"]["brightness"] == 255
    post.assert_not_awaited()
    read.assert_not_awaited()
    assert len(seen[WS_CALL_ACTION]) == 1


@pytest.mark.usefixtures("devices")
async def test_a_scene_reports_what_it_changed_without_a_wait(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A scene's own state never becomes "on", so nothing is awaited."""
    assert await async_setup_component(
        hass, "scene", {"scene": [{"name": "Movie", "entities": {"light.a": "on"}}]}
    )
    # Core adds the platform's entities after the setup call returns.
    await hass.async_block_till_done()

    resp = await _tools(component_core_client).ha_call_service(
        domain="scene", service="turn_on", entity_id="scene.movie", verbose=True
    )

    assert not {"verified_state", "partial"} & resp.keys()
    assert "light.a" in [record["entity_id"] for record in resp["result"]]
    lamp = hass.states.get("light.a")
    assert lamp is not None and lamp.state == "on"


@pytest.mark.parametrize(
    "fields",
    [
        {"entity_id": "light.a,light.b"},
        {"target": {"entity_id": ["light.a", "light.b"]}},
        {"entity_id": "light.a", "target": {"entity_id": "light.b"}},
        {"entity_id": "light.a", "data": {"label_id": "upstairs"}},
    ],
    ids=["comma-separated", "target-list", "both-arguments", "with-a-label-in-data"],
)
async def test_every_entity_a_call_names_is_reached_and_confirmed(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    fields: dict[str, Any],
) -> None:
    label = lr.async_get(hass).async_create("Upstairs")
    er.async_get(hass).async_update_entity("light.b", labels={label.label_id})

    resp = await _tools(component_core_client).ha_call_service(
        domain="light", service="turn_on", **fields
    )

    assert sorted(devices.targets()) == ["light.a", "light.b"]
    assert [r["state"] for r in resp["result"]] == ["on", "on"]
    assert "partial" not in resp


@pytest.mark.usefixtures("devices")
async def test_a_target_that_reaches_nothing_says_so(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core accepts the call and does nothing, which reads as a success."""
    label = lr.async_get(hass).async_create("Numbers")
    er.async_get(hass).async_update_entity("number.a", labels={label.label_id})

    resp = await _tools(component_core_client).ha_call_service(
        domain="light", service="turn_on", target={"label_id": label.label_id}
    )

    assert (resp["targets"], resp["result"]) == ([], [])
    (warning,) = _warnings(resp)
    assert "light.turn_on" in warning


@pytest.mark.usefixtures("devices")
async def test_a_missing_part_of_the_target_is_named_beside_what_ran(
    component_core_client: HomeAssistantClient,
) -> None:
    resp = await _tools(component_core_client).ha_call_service(
        domain="light",
        service="turn_on",
        target={"entity_id": "light.a", "area_id": "nowhere"},
    )

    assert resp["success"] is True
    assert resp["missing"] == {"area": ["nowhere"]}


async def test_a_service_response_comes_back_without_being_asked_for(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A light service answers no response; a script that stops with one does."""
    reply = {"answer": 42}
    assert await async_setup_component(
        hass,
        "script",
        {
            "script": {
                "answer": {
                    "sequence": [
                        {"variables": {"reply": reply}},
                        {"stop": "answered", "response_variable": "reply"},
                    ]
                }
            }
        },
    )

    resp = await _tools(component_core_client).ha_call_service(
        domain="script", service="answer"
    )

    assert resp["service_response"] == reply


async def test_a_group_that_would_reach_a_spared_member_is_refused(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    members = ["light.a", "light.b"]
    devices = await set_up_devices(
        hass,
        {"light.room": "on", "light.a": "on", "light.b": "on"},
        members={"light.room": members},
    )

    body = await rejected_call_body(
        _tools(component_core_client).ha_call_service(
            domain="light",
            service="turn_off",
            target={"entity_id": "light.room", "exclude": {"entity_id": "light.b"}},
        )
    )

    assert body["parameter"] == "target"
    assert "light.room would also change light.b" in body["error"]["message"]
    assert devices.calls == []


async def test_a_refusal_over_a_large_group_counts_the_members_it_leaves_out(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """An error that names a hidden entity is itself withheld, so the refusal
    cannot list a whole house."""
    members = [f"light.l{number}" for number in range(40)]
    await set_up_devices(
        hass,
        {"light.house": "on", **dict.fromkeys(members, "on")},
        members={"light.house": members},
    )

    body = await rejected_call_body(
        _tools(component_core_client).ha_call_service(
            domain="light",
            service="turn_off",
            target={"entity_id": ["light.house", members[0]]},
        )
    )

    message = body["error"]["message"]
    named = sum(
        f"{member}," in message or f"{member} " in message for member in members
    )
    assert 0 < named < 39
    assert f"and {39 - named} more" in message


async def test_an_error_of_one_device_comes_with_the_states_of_the_others(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    devices.behaviour["light.b"] = "fail_once"

    body = await rejected_call_body(
        _tools(component_core_client).ha_call_service(
            domain="light",
            service="turn_on",
            target={"entity_id": ["light.a", "light.b", "light.gone"]},
        )
    )

    assert "light.b did not answer" in body["error"]["message"]
    assert {r["entity_id"]: r["state"] for r in body["result"]} == {
        "light.a": "on",
        "light.b": "off",
    }
    assert body["missing"] == {"entity": ["light.gone"]}


async def test_an_entity_the_action_is_not_for_is_named_at_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await set_up_devices(hass, {"light.a": "off", "switch.c": "on"})

    resp = await _tools(component_core_client).ha_call_service(
        domain="light", service="turn_on", entity_id="switch.c"
    )

    assert resp["not_applicable"] == ["switch.c"]
    assert not {"partial", "verified_state"} & resp.keys()
    assert "light.turn_on" in resp["warnings"][0]


async def test_a_cover_that_does_not_move_is_unconfirmed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A stuck garage door read as closed: covers were never waited for."""
    covers = await set_up_devices(
        hass, {"cover.garage": "open", "cover.window": "open"}
    )
    covers.behaviour["cover.garage"] = "stay"

    resp = await _tools(component_core_client).ha_call_service(
        domain="cover", service="close_cover", entity_id="cover.garage,cover.window"
    )

    assert (resp["partial"], resp["unconfirmed"]) == (True, ["cover.garage"])


async def test_a_template_beside_an_entity_id_is_not_cut_at_its_commas(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    await _tools(component_core_client).ha_call_service(
        domain="light",
        service="turn_on",
        entity_id="light.a",
        target={"entity_id": "{{ ['light.b', 'x'] | first }}"},
    )

    assert sorted(devices.targets()) == ["light.a", "light.b"]


async def test_a_target_says_it_needs_the_component_without_it(
    core_client: HomeAssistantClient, devices: Devices
) -> None:
    body = await rejected_call_body(
        _tools(core_client).ha_call_service(
            domain="light", service="turn_on", target={"entity_id": "light.a"}
        )
    )

    assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert devices.calls == []


# --- what the component saw of the target --------------------------------------------


@pytest.mark.usefixtures("devices")
async def test_a_target_core_does_not_have_is_not_found_at_once(
    component_core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.cuisine"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    assert "light.cuisine" in str(exc.value)


async def test_a_target_that_stays_unavailable_is_unavailable_after_dispatch(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The error says the call went out, so a caller does not repeat it."""
    await _unavailable_lamp(hass)

    with pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert error_of(exc)["code"] == "ENTITY_UNAVAILABLE"
    assert '"dispatched": true' in str(exc.value)


async def test_a_target_removed_during_the_call_is_not_found_not_unavailable(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await _unavailable_lamp(hass, "remove")

    with pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"


async def test_the_broadcast_target_all_is_never_not_found(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    resp = await _tools(component_core_client).ha_call_service(
        domain="light", service="turn_on", entity_id="all"
    )

    assert resp["success"] is True
    assert sorted(devices.targets()) == ["light.a", "light.b"]


async def test_a_dispatched_call_that_never_confirms_is_partial_and_not_sent_again(
    component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    devices.behaviour["light.a"] = "stay"

    with _rest(component_core_client) as (post, _):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a,light.b"
        )

    assert (resp["success"], resp["partial"]) == (True, True)
    assert resp["unconfirmed"] == ["light.a"]
    assert "verified_state" not in resp
    assert len(devices.calls) == 2
    post.assert_not_awaited()


# --- the frame never reached the component: one REST POST ------------------------------


@pytest.mark.usefixtures("devices")
async def test_without_the_component_the_call_is_one_rest_post(
    core_client: HomeAssistantClient,
) -> None:
    with _rest(core_client) as (post, _):
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert (resp["success"], resp["verified_state"]) == (True, "on")
    post.assert_awaited_once()


@BOTH_SETTINGS
async def test_a_missing_command_invalidates_the_probe(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    monkeypatch: pytest.MonkeyPatch,
    fallback: bool,
) -> None:
    """Core refuses the command, or with the setting on, the
    call (which never ran) is posted once."""
    assert await get_component_caps(component_core_client) is not None
    monkeypatch.delitem(hass.data["websocket_api"], WS_CALL_ACTION)

    with (
        patch.object(service_calls, "invalidate_caps", wraps=invalidate_caps) as drop,
        _rest(component_core_client) as (post, _),
    ):
        resp = await _outcome(component_core_client)

    drop.assert_called_once_with(component_core_client)
    if fallback:
        assert resp["success"] is True
        post.assert_awaited_once()
        assert len(devices.calls) == 1
    else:
        assert resp["ha_error_code"] == "unknown_command"
        post.assert_not_awaited()
        assert devices.calls == []


@BOTH_SETTINGS
async def test_a_call_core_refuses_through_the_frame_is_its_error(
    component_core_client: HomeAssistantClient, devices: Devices, fallback: bool
) -> None:
    """The service raised inside the component, which may have changed
    something first: the refusal is the call's error, never posted again, with
    the setting on too."""
    devices.behaviour["light.a"] = "fail_once"

    with _rest(component_core_client) as (post, _):
        body = await rejected_call_body(
            _tools(component_core_client).ha_call_service(
                domain="light", service="turn_on", entity_id="light.a"
            )
        )

    assert body["service"] == "turn_on"
    post.assert_not_awaited()
    assert len(devices.calls) == 1


@BOTH_SETTINGS
async def test_a_socket_that_cannot_connect_fails_or_sends_one_rest_post(
    component_core_client: HomeAssistantClient, devices: Devices, fallback: bool
) -> None:
    """The call never reached the component: the error, or with the setting on
    the call's first and only landing by REST."""
    assert await get_component_caps(component_core_client) is not None
    await websocket_manager.disconnect()

    with (
        patch.object(
            HomeAssistantWebSocketClient,
            "connect",
            AsyncMock(side_effect=HomeAssistantConnectionError("refused")),
        ),
        _rest(component_core_client) as (post, _),
    ):
        resp = await _outcome(component_core_client)

    _never_ran_once(resp, post, devices, fallback=fallback, path=INFO_COMMAND)


@BOTH_SETTINGS
async def test_a_frame_never_sent_fails_or_falls_to_one_rest_post(
    component_core_client: HomeAssistantClient, devices: Devices, fallback: bool
) -> None:
    assert await get_component_caps(component_core_client) is not None
    socket = await pooled_socket(component_core_client)

    with (
        patch.object(
            socket,
            "send_command",
            side_effect=HomeAssistantCommandNotSent("WebSocket not authenticated"),
        ),
        _rest(component_core_client) as (post, _),
    ):
        resp = await _outcome(component_core_client)

    _never_ran_once(resp, post, devices, fallback=fallback)


async def _outcome(client: HomeAssistantClient) -> dict[str, Any]:
    """Turn ``light.a`` on: the result, or the rejection's body."""
    try:
        result: dict[str, Any] = await _tools(client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )
    except ToolError as exc:
        body: dict[str, Any] = json.loads(str(exc))
        return body
    return result


def _never_ran_once(
    resp: dict[str, Any],
    post: AsyncMock,
    devices: Devices,
    *,
    fallback: bool,
    path: str = WS_CALL_ACTION,
) -> None:
    """A call the component never received: the component's error, or with the
    setting on exactly one REST landing."""
    if fallback:
        assert resp["success"] is True
        post.assert_awaited_once()
        assert len(devices.calls) == 1
    else:
        assert resp["component_path"] == path
        post.assert_not_awaited()
        assert devices.calls == []


async def test_a_socket_that_drops_after_the_send_is_unanswered_and_never_posted(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, devices: Devices
) -> None:
    """The frame went out, so the call may have landed: re-posting it could
    apply it twice."""
    assert await get_component_caps(component_core_client) is not None
    socket = await pooled_socket(component_core_client)

    with (
        dropped_on(hass, WS_CALL_ACTION, socket),
        _rest(component_core_client) as (post, _),
    ):
        body = await rejected_call_body(
            _tools(component_core_client).ha_call_service(
                domain="light", service="turn_on", entity_id="light.a"
            )
        )

    assert "may have been applied" in body["error"]["message"]
    assert "Do not retry" in body["error"]["suggestions"][0]
    post.assert_not_awaited()


async def test_a_call_that_outlasts_the_wait_for_its_answer_is_partial(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long update or script is still running when the client stops waiting."""
    assert await get_component_caps(component_core_client) is not None
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 0.2)
    release = asyncio.Event()

    async def slow(*_: Any) -> None:
        await release.wait()

    with patch.object(devices.by_id["light.a"], "receive", slow):
        try:
            resp = await _tools(component_core_client).ha_call_service(
                domain="light", service="turn_on", target={"entity_id": "light.a"}
            )
        finally:
            release.set()
            # The call goes on without the client; let it end with the test.
            await hass.async_block_till_done(wait_background_tasks=True)

    assert (resp["success"], resp["partial"]) == (True, True)
    assert resp["target"] == {"entity_id": "light.a"}
    # The response, if the action has one, is lost with the answer.
    assert resp["service_response"] is None
    assert "response" in resp["warnings"][-1]


async def test_a_non_admins_call_that_outlasts_the_wait_is_partial(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    devices: Devices,
    hass_admin_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the component a non-admin's call goes over the WebSocket. Its
    timeout read as a failed connection, so a retry ran the service twice."""
    assert await async_setup_component(hass, "auth", {})
    await hass.auth.async_update_user(hass_admin_user, group_ids=[GROUP_ID_USER])
    assert await core_client.token_is_admin() is False
    monkeypatch.setattr(core_client, "timeout", 0.2)
    release = asyncio.Event()

    async def slow(*_: Any) -> None:
        await release.wait()

    with patch.object(devices.by_id["light.a"], "receive", slow):
        try:
            resp = await _tools(core_client).ha_call_service(
                domain="light", service="turn_on", entity_id="light.a"
            )
        finally:
            release.set()
            await hass.async_block_till_done(wait_background_tasks=True)

    assert (resp["success"], resp["partial"]) == (True, True)


@pytest.mark.usefixtures("devices")
async def test_a_call_that_never_connected_is_not_reported_as_sent(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection that timed out carried no call, so nothing is running."""
    assert await async_setup_component(hass, "auth", {})
    assert await core_client.token_is_admin() is True
    monkeypatch.setattr(
        core_client.httpx_client,
        "request",
        AsyncMock(side_effect=httpx.ConnectTimeout("no route")),
    )

    with pytest.raises(ToolError) as exc:
        await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a", wait=False
        )

    assert error_of(exc)["code"] == "CONNECTION_TIMEOUT"


# --- the REST path's own checks around the POST ---------------------------------------


@pytest.mark.usefixtures("devices")
async def test_a_rest_404_is_not_found_before_anything_is_posted(
    core_client: HomeAssistantClient,
) -> None:
    """A target that cannot exist is not waited for."""
    with (
        _rest(core_client) as (post, _),
        patch.object(
            tools_service, "wait_for_state_change", wraps=wait_for_state_change
        ) as wait,
        pytest.raises(ToolError) as exc,
    ):
        await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.cuisine"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    assert "light.cuisine" in str(exc.value)
    post.assert_not_awaited()
    wait.assert_not_called()


async def test_an_unavailable_target_is_posted_and_unavailable_after_the_wait(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The call may be what reconnects the device, so it goes out; only a
    re-read after the wait that is still unavailable says so."""
    await _unavailable_lamp(hass)

    with (
        _rest(core_client) as (post, _),
        patch.object(
            tools_service, "wait_for_state_change", wraps=wait_for_state_change
        ) as wait,
        pytest.raises(ToolError) as exc,
    ):
        await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert error_of(exc)["code"] == "ENTITY_UNAVAILABLE"
    assert '"dispatched": true' in str(exc.value)
    post.assert_awaited_once()
    wait.assert_called_once()


@pytest.mark.usefixtures("devices")
async def test_a_rest_404_for_the_broadcast_target_all_is_still_posted(
    core_client: HomeAssistantClient,
) -> None:
    with _rest(core_client) as (post, _):
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_off", entity_id="all"
        )

    assert resp["success"] is True
    post.assert_awaited_once()


@pytest.mark.parametrize(
    ("behaviour", "code"),
    [("off", None), ("remove", "ENTITY_NOT_FOUND")],
    ids=["reconnected-to-another-state", "removed"],
)
async def test_an_unavailable_target_that_changed_is_not_reported_unavailable(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    behaviour: str,
    code: str | None,
) -> None:
    """Reconnected to a state other than the one asked for: an unverified
    success. Removed meanwhile: not found."""
    await _unavailable_lamp(hass, behaviour)
    call = _tools(core_client).ha_call_service(
        domain="light", service="turn_on", entity_id="light.a"
    )

    if code is None:
        resp = await call
        assert resp["success"] is True
        assert any(UNVERIFIED in w for w in _warnings(resp))
    else:
        with pytest.raises(ToolError) as exc:
            await asyncio.gather(call)
        assert error_of(exc)["code"] == code


async def test_an_unanswered_re_read_after_the_wait_is_not_called_unavailable(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The re-read after the wait gets no answer: that proves nothing either way."""
    await _unavailable_lamp(hass)

    with ExitStack() as stack:

        async def wait_then_lose_rest(*args: Any, **kwargs: Any) -> Any:
            result = await wait_for_state_change(*args, **kwargs)
            stack.enter_context(
                patch.object(
                    core_client,
                    "get_entity_state",
                    AsyncMock(side_effect=HomeAssistantConnectionError("network blip")),
                )
            )
            return result

        stack.enter_context(
            patch.object(tools_service, "wait_for_state_change", wait_then_lose_rest)
        )
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert resp["success"] is True
    assert any(UNVERIFIED in w for w in _warnings(resp))
    assert not any("unavailable" in w.lower() for w in _warnings(resp))


async def test_an_unanswered_read_before_the_post_still_posts(
    core_client: HomeAssistantClient, devices: Devices
) -> None:
    with (
        patch.object(
            core_client,
            "get_entity_state",
            AsyncMock(side_effect=HomeAssistantConnectionError("network blip")),
        ),
        patch.object(
            core_client,
            "call_service_over_rest",
            wraps=core_client.call_service_over_rest,
        ) as post,
    ):
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert resp["success"] is True
    post.assert_awaited_once()
    assert len(devices.calls) == 1
