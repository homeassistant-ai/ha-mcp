"""``ha_eval_template``'s template, condition and trigger paths (#2522, #2632).

How the tool turns Core's ``render_template`` answer into a response or a
``ToolError``, how the component's ``template_diagnose`` adds the failing
line, the ``test_condition`` route and the ``subscribe_trigger`` wait. The
server's client is connected to the real ``hass``: Core renders every template
and checks every condition, and ``component_core_client`` adds the component's
own commands.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from homeassistant.components import websocket_api
from homeassistant.core import Context, HomeAssistant

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client import ws_command
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from ha_mcp.client.ws_command import RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS
from ha_mcp.tools import tools_utility
from ha_mcp.tools.component_api import get_component_caps
from ha_mcp.tools.tools_utility import UtilityTools

from ._command_faults import before_handling
from ._gateway import Gateway
from ._gateway import gateway as gateway
from ._gateway import gateway_client as gateway_client
from ._tool_errors import error_body
from ._ws_transport import abort_transport, until

DIAGNOSE = "ha_mcp_tools/template_diagnose"
# Runs far past any timeout; Core's sandbox caps a single range, so two nest.
RUNAWAY = (
    "{% for i in range(100000) %}{% for j in range(100000) %}{% endfor %}{% endfor %}"
)


_DOOR_OPEN = {
    "condition": "state",
    "entity_id": "binary_sensor.door",
    "state": "on",
}


async def _eval(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    args: dict[str, Any] = {
        "template": None,
        "condition": None,
        "trigger": None,
        "variables": None,
        "strict": False,
        "timeout": 3,
        "report_errors": True,
    }
    args.update(kwargs)
    return await UtilityTools(client).eval_template(**args)


async def _eval_error(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    with pytest.raises(ToolError) as exc:
        await _eval(client, **kwargs)
    return error_body(exc)


async def _socket(client: HomeAssistantClient) -> HomeAssistantWebSocketClient:
    """The pooled socket the tool sends ``test_condition`` and the diagnosis on."""
    return await websocket_manager.get_client(
        url=client.base_url, token=client.token, verify_ssl=False
    )


def _diagnose_calls(sent: AsyncMock) -> list[Any]:
    return [c for c in sent.call_args_list if c.args[0] == DIAGNOSE]


def _assert_line_lookup_failed(
    error: dict[str, Any], sent: AsyncMock, invalidated: MagicMock
) -> None:
    """Core's error stands, the missing line is explained, the caps are kept."""
    assert error["error"]["code"] == "VALIDATION_FAILED"
    assert "division by zero" in error["error"]["message"]
    assert "line" not in error
    assert error["line_unavailable"].startswith("line lookup failed")
    assert len(_diagnose_calls(sent)) == 1
    invalidated.assert_not_called()


@pytest.fixture
def invalidated(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """A spy on the tool's capability invalidation; the real one still runs."""
    spy = MagicMock(wraps=tools_utility.invalidate_caps)
    monkeypatch.setattr(tools_utility, "invalidate_caps", spy)
    yield spy


@pytest.fixture
async def component_socket(
    component_core_client: HomeAssistantClient,
) -> AsyncIterator[AsyncMock]:
    """A spy on what the tool sends the component; the component still answers.

    The capability probe runs first, so the spy sees only the tool's own calls.
    """
    assert await get_component_caps(component_core_client) is not None
    socket = await _socket(component_core_client)
    with patch.object(socket, "send_command", wraps=socket.send_command) as spy:
        yield spy


class TestArguments:
    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"template": "{{ 1 }}", "condition": {"condition": "state"}},
            {"template": "{{ 1 }}", "trigger": {"trigger": "event"}},
            {"condition": {"condition": "state"}, "trigger": {"trigger": "event"}},
        ],
    )
    async def test_exactly_one_of_template_condition_or_trigger(
        self, core_client: HomeAssistantClient, kwargs: dict[str, Any]
    ) -> None:
        error = await _eval_error(core_client, **kwargs)
        assert error["error"]["code"] == "VALIDATION_INVALID_PARAMETER"

    async def test_variables_reach_the_render(
        self, core_client: HomeAssistantClient
    ) -> None:
        data = await _eval(core_client, template="{{ foo * 2 }}", variables={"foo": 21})
        assert data["result"] == 42

    async def test_strict_makes_an_undefined_variable_an_error(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Without strict the same template renders empty with a warning."""
        error = await _eval_error(core_client, template="{{ missing }}", strict=True)
        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert "'missing' is undefined" in error["error"]["message"]


class TestTemplateResults:
    async def test_warnings_are_returned_with_the_result(
        self, core_client: HomeAssistantClient
    ) -> None:
        data = await _eval(core_client, template="{{ undefined_var }}x")

        assert data["success"] is True
        assert data["template"] == "{{ undefined_var }}x"
        assert data["result"] == "x"
        assert isinstance(data["listeners"], dict)
        assert any("'undefined_var' is undefined" in w for w in data["warnings"])

    async def test_home_assistant_error_text_is_the_message(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Without the component the error stands as Core reported it."""
        error = await _eval_error(
            core_client,
            template="{{ x }}{{ d.split('-') }}",
            variables={"d": {}},
        )

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert "has no attribute 'split'" in error["error"]["message"]
        assert any("'x' is undefined" in w for w in error["warnings"])
        assert "line" not in error
        assert "line_unavailable" not in error

    async def test_component_diagnosis_adds_the_failing_line(
        self, component_core_client: HomeAssistantClient, component_socket: AsyncMock
    ) -> None:
        """The line comes from the component's render with the same variables.

        Without ``v`` the template renders, so a line proves the variables
        reached the diagnosis.
        """
        template = "a\n\n{{ 1 / (v | int(1)) }}"

        error = await _eval_error(
            component_core_client, template=template, variables={"v": 0}
        )

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert "division by zero" in error["error"]["message"]
        assert error["line"] == 3
        assert error["source_line"] == "{{ 1 / (v | int(1)) }}"
        assert len(_diagnose_calls(component_socket)) == 1

    async def test_unanswered_line_lookup_keeps_home_assistant_error(
        self,
        component_core_client: HomeAssistantClient,
        component_socket: AsyncMock,
        invalidated: MagicMock,
    ) -> None:
        socket = await _socket(component_core_client)
        with patch.object(
            socket,
            "send_command",
            AsyncMock(side_effect=HomeAssistantCommandTimeout("no answer")),
        ) as sent:
            error = await _eval_error(component_core_client, template="{{ 1/0 }}")

        _assert_line_lookup_failed(error, sent, invalidated)

    async def test_dropped_line_lookup_keeps_home_assistant_error(
        self,
        component_core_client: HomeAssistantClient,
        component_socket: AsyncMock,
        invalidated: MagicMock,
    ) -> None:
        socket = await _socket(component_core_client)
        with patch.object(
            socket,
            "send_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("socket closed")),
        ) as sent:
            error = await _eval_error(component_core_client, template="{{ 1/0 }}")

        _assert_line_lookup_failed(error, sent, invalidated)

    async def test_unknown_command_invalidates_the_cached_caps(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        invalidated: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Cached caps name the command; a component downgraded since the
        probe no longer registers it, so Core answers it unknown_command."""
        monkeypatch.delitem(hass.data[websocket_api.DOMAIN], DIAGNOSE)

        error = await _eval_error(component_core_client, template="{{ 1/0 }}")

        invalidated.assert_called_once_with(component_core_client)
        assert "division by zero" in error["error"]["message"]
        assert DIAGNOSE in error["line_unavailable"]
        assert "Update" not in error["line_unavailable"]

    async def test_no_verdict_uses_the_component_error(
        self,
        component_core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """With report_errors off Core sends nothing; the component says why."""
        # Core never sends a verdict, so the client waits out the whole grace.
        monkeypatch.setattr(ws_command, "RENDER_VERDICT_GRACE_S", 0.2)
        error = await _eval_error(
            component_core_client, template="{% if %}", report_errors=False, timeout=1
        )

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert error["error"]["message"].startswith("TemplateSyntaxError")
        assert error["line"] == 1

    async def test_no_verdict_without_the_component_explains_itself(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(ws_command, "RENDER_VERDICT_GRACE_S", 0.2)
        error = await _eval_error(
            core_client, template="{% if %}", report_errors=False, timeout=1
        )

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert error["error"]["message"] == RENDER_NO_VERDICT_WITHOUT_REPORT_ERRORS

    async def test_no_verdict_that_timed_out_in_process_is_a_timeout(
        self, component_core_client: HomeAssistantClient, component_socket: AsyncMock
    ) -> None:
        """Core never answered, and the component's render ran out of time."""
        socket = await _socket(component_core_client)
        with patch.object(
            socket, "subscribe_command", AsyncMock(side_effect=TimeoutError)
        ):
            error = await _eval_error(
                component_core_client,
                template=RUNAWAY,
                report_errors=False,
                timeout=1,
            )

        assert error["error"]["code"] == "TIMEOUT_OPERATION"
        assert len(_diagnose_calls(component_socket)) == 1

    async def test_lost_verdict_with_report_errors_is_a_timeout(
        self, core_client: HomeAssistantClient
    ) -> None:
        """With report_errors Core always answers, so silence means it ran out."""
        socket = await _socket(core_client)
        with patch.object(
            socket, "subscribe_command", AsyncMock(side_effect=TimeoutError)
        ):
            error = await _eval_error(core_client, template="{{ 1 }}")

        assert error["error"]["code"] == "TIMEOUT_OPERATION"

    async def test_home_assistant_timeout_is_not_rendered_again(
        self, component_core_client: HomeAssistantClient, component_socket: AsyncMock
    ) -> None:
        error = await _eval_error(component_core_client, template=RUNAWAY, timeout=1)

        assert error["error"]["code"] == "TIMEOUT_OPERATION"
        assert "Exceeded maximum execution time" in error["error"]["message"]
        assert error["ha_error_code"] == "template_error"
        assert _diagnose_calls(component_socket) == []

    async def test_a_failed_template_is_no_error_in_the_log(
        self, core_client: HomeAssistantClient, caplog: pytest.LogCaptureFixture
    ) -> None:
        """The caller gets the error; the embedded server's log is the user's."""
        await _eval_error(core_client, template="{{ 1 / 0 }}")

        assert [
            r.message
            for r in caplog.records
            if r.name.startswith("ha_mcp") and r.levelname == "ERROR"
        ] == []

    async def test_client_side_fault_is_not_blamed_on_the_template(
        self, component_core_client: HomeAssistantClient, component_socket: AsyncMock
    ) -> None:
        """Variables the client cannot send fail on this side, not in the template."""
        error = await _eval_error(
            component_core_client,
            template="{{ ids }}",
            variables={"ids": {"a", "b"}},
        )

        assert error["error"]["code"] == "INTERNAL_ERROR"
        assert _diagnose_calls(component_socket) == []


_UNKNOWN_DEVICE = {"device_id": "no_such_device", "domain": "light"}


def _assert_admin_refusal(error: dict[str, Any]) -> None:
    """Core's ``unauthorized``, coded as a permission error without the schema
    advice or the client's prefix."""
    assert error["error"]["code"] == "AUTH_INSUFFICIENT_PERMISSIONS"
    assert error["ha_error_code"] == "unauthorized"
    assert "failed:" not in error["error"]["message"]
    assert "schema" not in json.dumps(error)


class TestCondition:
    async def test_condition_result_and_template_errors(
        self, core_client: HomeAssistantClient
    ) -> None:
        condition = {"condition": "template", "value_template": "{{ undefined_var }}"}

        data = await _eval(core_client, condition=condition)

        assert data["success"] is True
        assert data["condition"] == condition
        assert data["result"] is False
        assert any("'undefined_var' is undefined" in w for w in data["template_errors"])

    async def test_variables_reach_the_condition_and_no_errors_mean_no_template_errors(
        self, core_client: HomeAssistantClient
    ) -> None:
        condition = {"condition": "template", "value_template": "{{ a == 1 }}"}

        data = await _eval(core_client, condition=condition, variables={"a": 1})

        assert data["result"] is True
        assert "template_errors" not in data

    async def test_template_shorthand_condition_reaches_core(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A bare template, which Core accepts as a condition, is checked and
        not refused here for not being an object."""
        hass.states.async_set("sun.sun", "up")
        condition = "{{ is_state('sun.sun', 'up') }}"

        data = await _eval(core_client, condition=condition)

        assert data["result"] is True
        assert data["condition"] == condition

    async def test_watch_returns_each_result_core_sends_and_stops_listening(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A watched condition reports its current result and each change, and
        Core's subscription is released when the wait ends."""
        hass.states.async_set("binary_sensor.door", "off")
        listening = hass.bus.async_listeners().get("state_changed", 0)
        watch = asyncio.create_task(
            _eval(core_client, condition=_DOOR_OPEN, watch=True, timeout=1)
        )
        await until(
            lambda: hass.bus.async_listeners().get("state_changed", 0) > listening
        )
        hass.states.async_set("binary_sensor.door", "on")
        data = await watch
        await hass.async_block_till_done()

        assert data["results"] == [{"result": False}, {"result": True}]
        assert data["timeout"] == 1
        assert hass.bus.async_listeners().get("state_changed", 0) == listening

    async def test_dropped_connection_is_an_error_not_a_watch_that_ended(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        socket = await _socket(core_client)
        listening = hass.bus.async_listeners().get("state_changed", 0)
        watch = asyncio.create_task(
            _eval(core_client, condition=_DOOR_OPEN, watch=True, timeout=30)
        )
        await until(
            lambda: hass.bus.async_listeners().get("state_changed", 0) > listening
        )
        # Its answer comes after the subscription's, so that one is read too.
        await socket.send_command("get_config")
        abort_transport(socket)

        with pytest.raises(ToolError) as exc:
            await asyncio.wait_for(watch, timeout=5)

        assert error_body(exc)["error"]["code"].startswith("CONNECTION")

    async def test_rejected_condition_keeps_home_assistant_message(
        self, core_client: HomeAssistantClient
    ) -> None:
        error = await _eval_error(core_client, condition={"condition": "nope"})

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert "nope" in error["error"]["message"]
        assert not error["error"]["message"].startswith("Command failed")
        assert error["ha_error_code"]

    async def test_unknown_device_gets_the_condition_advice(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Core sends a config it cannot use as ``home_assistant_error`` too."""
        condition = {"condition": "device", **_UNKNOWN_DEVICE, "type": "is_on"}
        error = await _eval_error(core_client, condition=condition)

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert error["ha_error_code"] == "home_assistant_error"
        assert "condition schema" in " ".join(error["error"]["suggestions"])

    async def test_non_admin_token_is_a_permission_error(
        self, read_only_client: HomeAssistantClient
    ) -> None:
        """test_condition is admin-only: a valid condition is not blamed."""
        condition = {"condition": "state", "entity_id": "sun.sun", "state": "x"}

        error = await _eval_error(read_only_client, condition=condition)

        _assert_admin_refusal(error)
        assert error["condition"] == condition

    async def test_transport_failure_names_the_condition(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        condition = {"condition": "state", "entity_id": "sun.sun", "state": "x"}
        socket = await _socket(core_client)
        with patch.object(
            socket,
            "send_command",
            AsyncMock(side_effect=HomeAssistantConnectionError("socket closed")),
        ):
            error = await _eval_error(core_client, condition=condition)

        assert error["condition"] == condition
        assert "template" not in error


_DOORBELL = {"trigger": "event", "event_type": "{{ kind }}"}
# The templated event_type shows that ``variables`` reach the trigger's templates.
_DOORBELL_WAIT: dict[str, Any] = {
    "trigger": _DOORBELL,
    "variables": {"kind": "door_bell"},
}


def _listening(hass: HomeAssistant) -> bool:
    """Whether a trigger is attached to the ``door_bell`` event."""
    return "door_bell" in hass.bus.async_listeners()


class TestTrigger:
    @pytest.mark.parametrize("trigger", [_DOORBELL, [_DOORBELL]], ids=["dict", "list"])
    async def test_firing_returns_the_trigger_variables_and_stops_listening(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        trigger: dict[str, Any] | list[dict[str, Any]],
    ) -> None:
        """The trigger's own templates see ``variables``; the first firing's
        ``trigger`` variables come back and the subscription is released."""
        wait = asyncio.create_task(
            _eval(core_client, **{**_DOORBELL_WAIT, "trigger": trigger})
        )
        await until(lambda: _listening(hass))
        fired = Context()
        hass.bus.async_fire("door_bell", {"button": "front"}, context=fired)
        data = await wait
        await hass.async_block_till_done()

        assert data["success"] is True
        assert data["trigger"] == trigger
        assert data["triggered"] is True
        assert data["timeout"] == 3
        assert data["variables"]["trigger"]["event"]["data"] == {"button": "front"}
        assert data["context"]["id"] == fired.id
        assert not _listening(hass)

    async def test_no_firing_within_the_timeout_is_not_an_error(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The wait lasts the given timeout and the reply echoes it; a trigger
        without variables is sent without them, which Core's schema requires."""
        waits: list[float] = []
        wait_for = asyncio.wait_for

        def spy(awaitable: Any, timeout: float) -> Any:
            caller = inspect.currentframe().f_back  # type: ignore[union-attr]
            if caller and caller.f_code.co_name == "_wait_for_trigger":
                waits.append(timeout)
            return wait_for(awaitable, timeout)

        monkeypatch.setattr(asyncio, "wait_for", spy)
        data = await _eval(
            core_client,
            trigger={"trigger": "event", "event_type": "door_bell"},
            timeout=1,
        )
        await hass.async_block_till_done()

        assert data["triggered"] is False
        assert waits == [1]
        assert data["timeout"] == 1
        assert data["variables"] is None
        assert not _listening(hass)

    async def test_a_cancelled_wait_stops_listening(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A request cancelled mid-wait, as MCP cancels one, still releases
        Core's subscription."""
        scope = anyio.CancelScope()

        async def wait() -> None:
            with scope:
                await _eval(core_client, **_DOORBELL_WAIT, timeout=30)

        socket = await _socket(core_client)
        task = asyncio.create_task(wait())
        await until(lambda: _listening(hass))
        # Once this answer is read, so is the subscription's result (see the
        # dropped-connection test), so the cancel lands in the wait and not in
        # the subscribe phase, whose cancellation the client handles itself.
        await socket.send_command("get_config")
        scope.cancel()
        await asyncio.wait_for(task, timeout=5)

        await until(lambda: not _listening(hass))

    async def test_rejected_trigger_keeps_home_assistant_message(
        self, core_client: HomeAssistantClient
    ) -> None:
        error = await _eval_error(core_client, trigger={"trigger": "nope"})

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert "nope" in error["error"]["message"]
        assert "failed:" not in error["error"]["message"]
        assert error["ha_error_code"]
        assert error["trigger"] == {"trigger": "nope"}
        assert "trigger schema" in " ".join(error["error"]["suggestions"])

    async def test_unknown_device_gets_the_trigger_advice(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Core sends a config it cannot use as ``home_assistant_error`` too."""
        trigger = {"trigger": "device", **_UNKNOWN_DEVICE, "type": "turned_on"}

        error = await _eval_error(core_client, trigger=trigger)

        assert error["error"]["code"] == "VALIDATION_FAILED"
        assert error["ha_error_code"] == "home_assistant_error"
        assert "trigger schema" in " ".join(error["error"]["suggestions"])

    async def test_non_admin_token_is_a_permission_error(
        self, read_only_client: HomeAssistantClient
    ) -> None:
        """subscribe_trigger is admin-only: a valid trigger is not blamed."""
        error = await _eval_error(read_only_client, **_DOORBELL_WAIT)

        _assert_admin_refusal(error)
        assert error["trigger"] == _DOORBELL

    async def test_dropped_connection_is_an_error_not_a_trigger_that_did_not_fire(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """The socket drops after Core accepted the subscription: the wait ends
        in an error, not in triggered=false."""
        socket = await _socket(core_client)
        wait = asyncio.create_task(_eval(core_client, **_DOORBELL_WAIT))
        await until(lambda: _listening(hass))
        # The listener is attached, so Core has only the subscription's result
        # left to send, and sends it before it reads this later command. Once
        # this answer is read, so is that result.
        await socket.send_command("get_config")
        abort_transport(socket)

        with pytest.raises(ToolError) as exc:
            await asyncio.wait_for(wait, timeout=5)

        error = error_body(exc)
        assert error["error"]["code"].startswith("CONNECTION")
        assert "waiting for the trigger" in error["error"]["message"]
        assert error["trigger"] == _DOORBELL


@pytest.mark.parametrize(
    "mode",
    [
        {"condition": _DOOR_OPEN, "watch": True},
        {"trigger": {"trigger": "event", "event_type": "door_bell"}},
    ],
    ids=["watch", "trigger"],
)
async def test_a_request_cancelled_while_it_stops_listening_does_not_answer(
    hass: HomeAssistant, core_client: HomeAssistantClient, mode: dict[str, Any]
) -> None:
    scope = anyio.CancelScope()

    with (
        before_handling(hass, "unsubscribe_events", lambda _: scope.cancel()),
        scope,
    ):
        await _eval(core_client, **mode, timeout=1)

    assert scope.cancelled_caught


@pytest.mark.parametrize(
    ("mode", "template_advice"),
    [
        ({"template": "{{ 1 }}"}, True),
        (
            {"condition": {"condition": "state", "entity_id": "sun.sun", "state": "x"}},
            False,
        ),
        ({"trigger": {"trigger": "event", "event_type": "door_bell"}}, False),
    ],
    ids=["template", "condition", "trigger"],
)
async def test_a_403_on_the_socket_gets_the_reverse_proxy_advice(
    gateway: Gateway,
    gateway_client: HomeAssistantClient,
    mode: dict[str, Any],
    template_advice: bool,
) -> None:
    """A proxy that refuses the WebSocket answers the upgrade with 403; the
    template hints come only with a template."""
    gateway.upgrade_status = 403

    body = await _eval_error(gateway_client, **mode)

    suggestions = " ".join(body["error"]["suggestions"])
    assert "403 Forbidden" in suggestions
    assert ("template" in suggestions.lower()) is template_advice
