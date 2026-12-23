"""``ha_call_service`` through the component's ``call_action``, or Core's REST API.

A plain call goes to the component as one ``ha_mcp_tools/call_action`` frame
that runs Core's own ``homeassistant__call_action`` tool and returns Core's
answer and context id. A single effective entity is state-confirmed after
dispatch; multi-entity and non-state-changing calls are not waited on.
Without the component, the frozen legacy REST route posts once and waits for
the state change. A frame that was sent but never answered is reported
partial with an unknown outcome and never sent again (at most once).

The lights and the number are devices below Core's own ``light`` and
``number`` integrations (``_switched_states``); the services, states, events
and transitions are Core's.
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
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from ha_mcp.tools import action_call, tools_service
from ha_mcp.tools.component_api import INFO_COMMAND, get_component_caps, invalidate_caps
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools
from ha_mcp.tools.ws_waiters import wait_for_state_change

from ._command_faults import dropped_on, pooled_socket, received
from ._component_frames import BOTH_SETTINGS
from ._llm_api_helpers import set_up_core_apis
from ._switched_states import UNAVAILABLE, Devices, set_up_devices
from ._tool_errors import error_of, rejected_call_body

CALL_ACTION = "ha_mcp_tools/call_action"
NOT_PROOF = "does NOT prove"
UNVERIFIED = "state change could not be verified"


@pytest.fixture(autouse=True)
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture(autouse=True)
def _short_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A target that never confirms gives up quickly."""
    monkeypatch.setattr(tools_service, "CONFIRMATION_TIMEOUT_S", 0.5)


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
    return ServiceTools(client, DeviceControlTools(client))


@contextmanager
def _rest(client: HomeAssistantClient) -> Iterator[tuple[AsyncMock, AsyncMock]]:
    """Spies on the legacy REST POST and the REST state reads."""
    with (
        patch.object(client, "call_service", wraps=client.call_service) as post,
        patch.object(client, "get_entity_state", wraps=client.get_entity_state) as read,
    ):
        yield post, read


def _warnings(resp: dict[str, Any]) -> list[str]:
    return list(resp.get("warnings", []))


# --- the component serves a plain call through call_action --------------------


@pytest.mark.usefixtures("devices")
async def test_a_confirmable_call_is_one_frame_and_confirms_the_target(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with (
        received(hass, CALL_ACTION) as seen,
        _rest(component_core_client) as (
            post,
            _,
        ),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light",
            service="turn_on",
            entity_id="light.a",
            data={"brightness": 255},
        )

    assert (resp["success"], resp["verified_state"]) == (True, "on")
    assert "partial" not in resp
    assert "service_response" not in resp
    (record,) = resp["result"]
    assert (record["entity_id"], record["state"]) == ("light.a", "on")
    assert resp["entity_id"] == "light.a"
    assert resp["target"] == {"entity_id": "light.a"}
    assert resp["context_id"]
    assert resp["context"] == {"id": resp["context_id"]}
    post.assert_not_awaited()
    frames = seen[CALL_ACTION]
    assert [frame["action"] for frame in frames] == ["light.turn_on"]
    assert frames[0]["target"] == {"entity_id": "light.a"}
    assert frames[0]["data"] == {"brightness": 255}


@pytest.mark.usefixtures("devices")
async def test_a_service_with_no_known_end_state_confirms_on_any_change(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with received(hass, CALL_ACTION) as seen:
        resp = await _tools(component_core_client).ha_call_service(
            domain="number",
            service="set_value",
            entity_id="number.a",
            data={"value": 21},
        )

    number = hass.states.get("number.a")
    assert number is not None
    assert resp["verified_state"] == number.state
    assert [frame["action"] for frame in seen[CALL_ACTION]] == ["number.set_value"]
    assert seen[CALL_ACTION][0]["data"] == {"value": 21}


@pytest.mark.usefixtures("devices")
async def test_a_scene_call_is_dispatched_and_not_waited_on(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A scene's own state never becomes "on", so the call is not waited on."""
    assert await async_setup_component(
        hass, "scene", {"scene": [{"name": "Movie", "entities": {"light.a": "on"}}]}
    )
    await hass.async_block_till_done()
    assert hass.states.get("scene.movie") is not None

    with (
        received(hass, CALL_ACTION) as seen,
        _rest(component_core_client) as (
            post,
            _,
        ),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="scene", service="turn_on", entity_id="scene.movie"
        )

    assert resp["success"] is True
    assert "verified_state" not in resp
    assert "partial" not in resp
    assert isinstance(resp["result"], list)
    lamp = hass.states.get("light.a")
    assert lamp is not None and lamp.state == "on"
    post.assert_not_awaited()
    assert [frame["action"] for frame in seen[CALL_ACTION]] == ["scene.turn_on"]


@pytest.mark.usefixtures("devices")
@pytest.mark.parametrize(
    ("entity_id", "verbose"),
    [("light.a", True), ("light.a,light.b", False)],
    ids=["verbose", "comma-separated-targets"],
)
async def test_verbose_and_comma_targets_reach_the_component_without_a_wait(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_id: str,
    verbose: bool,
) -> None:
    """Verbose is a legacy-only projection; a comma list is several entities."""
    with (
        received(hass, CALL_ACTION) as seen,
        _rest(component_core_client) as (
            post,
            _,
        ),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id=entity_id, verbose=verbose
        )

    assert resp["success"] is True
    if entity_id == "light.a":
        assert resp["verified_state"] == "on"
    else:
        assert "verified_state" not in resp
    assert isinstance(resp["result"], list)
    post.assert_not_awaited()
    frames = seen[CALL_ACTION]
    assert [frame["action"] for frame in frames] == ["light.turn_on"]
    assert frames[0]["target"] == {"entity_id": entity_id}


async def test_a_service_response_comes_back_through_the_frame(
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

    with (
        received(hass, CALL_ACTION) as seen,
        _rest(component_core_client) as (
            post,
            _,
        ),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="script", service="answer", return_response=True
        )

    assert resp["service_response"] == reply
    assert resp["context_id"]
    assert not any(NOT_PROOF in w for w in _warnings(resp))
    assert [frame["action"] for frame in seen[CALL_ACTION]] == ["script.answer"]
    post.assert_not_awaited()


# --- what the call says about its target --------------------------------------


@pytest.mark.usefixtures("devices")
async def test_a_target_core_does_not_have_is_not_found_at_once(
    component_core_client: HomeAssistantClient,
) -> None:
    with _rest(component_core_client) as (post, _), pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.cuisine"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"
    assert "light.cuisine" in str(exc.value)
    post.assert_not_awaited()


async def test_a_target_that_stays_unavailable_is_unavailable_after_dispatch(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The error says the call went out, so a caller does not repeat it."""
    await _unavailable_lamp(hass)

    with _rest(component_core_client) as (post, _), pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert error_of(exc)["code"] == "ENTITY_UNAVAILABLE"
    assert '"dispatched": true' in str(exc.value)
    post.assert_not_awaited()


async def test_a_target_removed_during_the_call_is_not_found_not_unavailable(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await _unavailable_lamp(hass, "remove")

    with pytest.raises(ToolError) as exc:
        await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert error_of(exc)["code"] == "ENTITY_NOT_FOUND"


@pytest.mark.usefixtures("devices")
async def test_the_broadcast_target_all_is_dispatched_without_a_wait(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """``all`` is no single real entity, so the call is dispatched as Core takes it."""
    with received(hass, CALL_ACTION) as seen:
        resp = await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_off", entity_id="all"
        )

    assert resp["success"] is True
    assert "partial" not in resp
    assert resp["entity_id"] == "all"
    assert [frame["target"] for frame in seen[CALL_ACTION]] == [{"entity_id": "all"}]


async def test_a_dispatched_call_that_never_confirms_is_unverified_and_not_sent_again(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
) -> None:
    devices.behaviour["light.a"] = "stay"

    with received(hass, CALL_ACTION) as seen, _rest(component_core_client) as (post, _):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert resp["success"] is True
    assert "verified_state" not in resp
    assert any(UNVERIFIED in w for w in _warnings(resp))
    assert len(devices.calls) == 1
    assert len(seen[CALL_ACTION]) == 1
    post.assert_not_awaited()


# --- the frame never reached the component: the fallback rule -----------------


@pytest.mark.usefixtures("devices")
async def test_without_the_component_the_call_is_one_rest_post(
    core_client: HomeAssistantClient,
) -> None:
    with _rest(core_client) as (post, _):
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert (resp["success"], resp["verified_state"]) == (True, "on")
    assert resp["result"]
    post.assert_awaited_once()


@BOTH_SETTINGS
async def test_a_missing_command_invalidates_the_probe(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    monkeypatch: pytest.MonkeyPatch,
    fallback: bool,
) -> None:
    """Core refuses the command, or with the setting on, the call (which
    never ran) is posted once."""
    assert await get_component_caps(component_core_client) is not None
    monkeypatch.delitem(hass.data["websocket_api"], CALL_ACTION)

    with (
        patch.object(action_call, "invalidate_caps", wraps=invalidate_caps) as drop,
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
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    fallback: bool,
) -> None:
    """The service raised inside the component: the refusal is the call's
    error, never posted again, with the setting on too."""
    devices.behaviour["light.a"] = "fail_once"

    with _rest(component_core_client) as (post, _):
        body = await rejected_call_body(
            _tools(component_core_client).ha_call_service(
                domain="light", service="turn_on", entity_id="light.a"
            )
        )

    assert body["service"] == "turn_on"
    assert body["error"]["code"] == "SERVICE_CALL_FAILED"
    post.assert_not_awaited()
    assert len(devices.calls) == 1


@BOTH_SETTINGS
async def test_a_socket_that_cannot_connect_fails_or_sends_one_rest_post(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    fallback: bool,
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
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
    fallback: bool,
) -> None:
    assert await get_component_caps(component_core_client) is not None
    socket = await pooled_socket(component_core_client)
    original_hidden = tools_service.load_service_target_hidden

    with ExitStack() as stack:

        async def refuse_call_action_after_target(*args: Any, **kwargs: Any) -> Any:
            hidden = await original_hidden(*args, **kwargs)
            stack.enter_context(
                patch.object(
                    socket,
                    "send_command",
                    AsyncMock(
                        side_effect=HomeAssistantCommandNotSent(
                            "WebSocket not authenticated"
                        )
                    ),
                )
            )
            return hidden

        stack.enter_context(
            patch.object(
                tools_service,
                "load_service_target_hidden",
                refuse_call_action_after_target,
            )
        )
        post, _ = stack.enter_context(_rest(component_core_client))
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
    path: str = CALL_ACTION,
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


async def test_a_socket_that_drops_after_the_send_is_partial_and_never_posted(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    devices: Devices,
) -> None:
    """The frame went out, so the call may have landed: re-posting it could apply
    it twice. Its answer is lost too, and the null response says so."""
    assert await get_component_caps(component_core_client) is not None
    socket = await pooled_socket(component_core_client)

    with (
        dropped_on(hass, CALL_ACTION, socket),
        _rest(component_core_client) as (post, _),
    ):
        resp = await _tools(component_core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a", return_response=True
        )

    assert (resp["success"], resp["partial"], resp["outcome"]) == (
        True,
        True,
        "unknown",
    )
    assert resp["service_response"] is None
    assert any(NOT_PROOF in w for w in _warnings(resp))
    post.assert_not_awaited()


# --- the REST path's own checks around the POST -------------------------------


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
            core_client, "call_service", wraps=core_client.call_service
        ) as post,
    ):
        resp = await _tools(core_client).ha_call_service(
            domain="light", service="turn_on", entity_id="light.a"
        )

    assert resp["success"] is True
    post.assert_awaited_once()
    assert len(devices.calls) == 1


async def test_a_connect_timeout_before_the_post_is_reported_as_unsent(
    core_client: HomeAssistantClient, devices: Devices
) -> None:
    """A connect timeout proves the POST never left: not a partial write."""
    with (
        patch.object(
            core_client,
            "call_service",
            AsyncMock(
                side_effect=HomeAssistantConnectionError(
                    "Request timeout: connect timed out"
                )
            ),
        ) as post,
        pytest.raises(ToolError) as exc,
    ):
        post.side_effect.__cause__ = httpx.ConnectTimeout("connect timed out")
        await _tools(core_client).ha_call_service(
            domain="light",
            service="turn_on",
            entity_id="light.a",
            wait=False,
        )

    body = error_of(exc)
    assert body["code"] == "CONNECTION_TIMEOUT", body
    assert "Request timeout before send" in body["message"], body
    assert devices.calls == []
    post.assert_awaited_once()
