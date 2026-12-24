"""The error of a service that failed after it ran says it may have run.

Core runs a service asked for its response, then refuses the response when it
is not a mapping. The write has landed by then, as it may have when a service
raises. Through the component Core's own error comes back, and the event Core
fires when it starts an action says whether it did. Without it, Core's REST
POST answers only a server error, so the tool's error says the same of every
call that asked for a response. Nothing is sent again. The service is a
handler in Core's ``hass.services`` registered with an optional response; it
writes a state and returns nothing. Core's own ``light`` services take no
response request at all, so the confirmable one here is ``test.turn_on``.
"""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client import websocket_client
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.service_response import (
    RESPONSE_CALL_FAILED_HINT,
    SERVICE_FAILED_AFTER_DISPATCH_HINT,
)
from ha_mcp.tools.tools_service import ServiceTools

from ._switched_states import set_up_call_action
from ._tool_errors import error_of


class Counter:
    """``test.turn_on`` and ``counter.bump``: each writes ``test.a`` / ``sensor.count``
    and returns no response. ``counter.fail``, ``counter.crash`` and
    ``counter.invalid`` write ``sensor.count``, then raise a ``HomeAssistantError``
    / a ``ValueError`` / a ``vol.Invalid``."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls = 0
        for domain, service in (
            ("test", "turn_on"),
            ("counter", "bump"),
            ("counter", "fail"),
            ("counter", "crash"),
            ("counter", "invalid"),
        ):
            hass.services.async_register(
                domain,
                service,
                self._handle,
                supports_response=SupportsResponse.OPTIONAL,
            )
        hass.states.async_set("test.a", "off")
        hass.states.async_set("sensor.count", "0")

    async def _handle(self, call: ServiceCall) -> ServiceResponse:
        self.calls += 1
        if call.service == "turn_on":
            self.hass.states.async_set("test.a", "on")
        else:
            self.hass.states.async_set("sensor.count", str(self.calls))
        if call.service == "fail":
            raise HomeAssistantError("upstream failed")
        if call.service == "crash":
            raise ValueError("library bug")
        if call.service == "invalid":
            raise vol.Invalid("upstream rejected the value")
        return None


@pytest.fixture(autouse=True)
async def _call_action(hass: HomeAssistant) -> None:
    await set_up_call_action(hass)


@pytest.fixture
def counter(hass: HomeAssistant) -> Counter:
    return Counter(hass)


def _may_have_run_hints(exc: pytest.ExceptionInfo[ToolError]) -> list[str]:
    suggestions: list[str] = error_of(exc)["suggestions"]
    return [hint for hint in suggestions if RESPONSE_CALL_FAILED_HINT in hint]


async def test_without_the_component_a_rejected_response_is_not_called_again(
    hass: HomeAssistant, core_client: HomeAssistantClient, counter: Counter
) -> None:
    with pytest.raises(ToolError) as exc:
        await ServiceTools(core_client).ha_call_service(
            domain="counter", service="bump", return_response=True
        )

    (hint,) = _may_have_run_hints(exc)
    assert COMPONENT_INSTALL_HINT in hint
    state = hass.states.get("sensor.count")
    assert state is not None and state.state == "1"
    assert counter.calls == 1


@pytest.mark.parametrize("service", ["bump", "fail", "crash", "invalid"])
async def test_a_call_that_fails_after_it_ran_says_so_and_is_not_sent_again(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    counter: Counter,
    service: str,
) -> None:
    """``bump`` returns no response, which Core rejects; the others raise."""
    with pytest.raises(ToolError) as exc:
        await ServiceTools(component_core_client).ha_call_service(
            domain="counter", service=service
        )

    assert counter.calls == 1
    state = hass.states.get("sensor.count")
    assert state is not None and state.state == "1"
    assert SERVICE_FAILED_AFTER_DISPATCH_HINT in error_of(exc)["suggestions"]


async def test_a_failed_response_call_does_not_wait_for_its_target_to_change(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The handler raised, so the wait for the target's new state could only
    run out: the error is reported at once, well inside the client's own wait."""

    async def _fail(call: ServiceCall) -> ServiceResponse:
        raise HomeAssistantError("upstream failed")

    hass.services.async_register(
        "test", "toggle", _fail, supports_response=SupportsResponse.OPTIONAL
    )
    hass.states.async_set("test.a", "off")
    monkeypatch.setattr(websocket_client, "DEFAULT_COMMAND_WAIT_TIMEOUT", 1.0)

    with pytest.raises(ToolError) as exc:
        await ServiceTools(component_core_client).ha_call_service(
            domain="test", service="toggle", entity_id="test.a", return_response=True
        )

    assert SERVICE_FAILED_AFTER_DISPATCH_HINT in error_of(exc)["suggestions"]


async def test_a_response_call_core_refuses_by_schema_stays_a_validation_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core checks the schema before the service runs, so nothing ran: the
    component's refusal is the error, and nothing says the call may have run."""
    calls: list[ServiceCall] = []

    async def _handle(call: ServiceCall) -> ServiceResponse:
        calls.append(call)
        return {}

    hass.services.async_register(
        "counter",
        "strict",
        _handle,
        schema=vol.Schema({vol.Required("amount"): int}),
        supports_response=SupportsResponse.OPTIONAL,
    )

    with pytest.raises(ToolError) as exc:
        await ServiceTools(component_core_client).ha_call_service(
            domain="counter", service="strict", return_response=True
        )

    assert error_of(exc)["code"] == "VALIDATION_FAILED"
    assert calls == []
    assert SERVICE_FAILED_AFTER_DISPATCH_HINT not in str(exc.value)


async def test_a_rejected_response_inside_the_service_is_its_failure(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A handler whose own service call gets a rejected response stops there:
    the outer call failed, it did not run with a rejected response."""
    finished: list[ServiceCall] = []

    async def _bad(call: ServiceCall) -> ServiceResponse:
        return None

    async def _outer(call: ServiceCall) -> ServiceResponse:
        await hass.services.async_call(
            "counter", "bad", blocking=True, return_response=True
        )
        finished.append(call)
        return {}

    for service, handler in (("bad", _bad), ("outer", _outer)):
        hass.services.async_register(
            "counter", service, handler, supports_response=SupportsResponse.OPTIONAL
        )

    with pytest.raises(ToolError) as exc:
        await ServiceTools(component_core_client).ha_call_service(
            domain="counter", service="outer", return_response=True
        )

    assert finished == []
    assert SERVICE_FAILED_AFTER_DISPATCH_HINT in error_of(exc)["suggestions"]
