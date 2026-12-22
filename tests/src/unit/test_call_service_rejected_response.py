"""A service whose response Core refuses is reported as Core's error.

Core runs a service asked for its response, then refuses the response when it
is not a mapping (``service_reponse_invalid``). The write has landed by then.
Through the component's ``call_action`` route, Core returns that refusal as its
answer and ``ha_call_service`` reports it as a structured ``SERVICE_CALL_FAILED``
with Core's message; nothing is sent again. Without the component, Core's REST
POST answers only a server error, so the tool's error says the service may have
run and sends nothing again. The service is a handler in Core's
``hass.services`` registered with an optional response; it writes a state and
returns nothing. Core's own ``light`` services take no response request at all,
so the confirmable one here is ``test.turn_on``.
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
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.service_response import RESPONSE_CALL_FAILED_HINT
from ha_mcp.tools.tools_service import ServiceTools

from ._llm_api_helpers import set_up_core_apis
from ._tool_errors import error_body, error_of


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
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture
def counter(hass: HomeAssistant) -> Counter:
    return Counter(hass)


def _may_have_run_hints(exc: pytest.ExceptionInfo[ToolError]) -> list[str]:
    suggestions: list[str] = error_of(exc)["suggestions"]
    return [hint for hint in suggestions if RESPONSE_CALL_FAILED_HINT in hint]


async def test_a_rejected_response_through_core_is_reported_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, counter: Counter
) -> None:
    """Through the component, Core's refusal of the response is the call's error,
    and the call is not sent again."""
    with pytest.raises(ToolError) as exc:
        await ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        ).ha_call_service(
            domain="test", service="turn_on", entity_id="test.a", return_response=True
        )

    error = error_of(exc)
    assert error["code"] == "SERVICE_CALL_FAILED"
    assert "returned action response" in error["message"]
    assert not any("toggle" in hint.lower() for hint in error["suggestions"])
    body = error_body(exc)
    assert body["context_id"]
    assert body["context"] == {"id": body["context_id"]}
    state = hass.states.get("test.a")
    assert state is not None and state.state == "on"
    assert counter.calls == 1


async def test_without_the_component_a_rejected_response_is_not_called_again(
    hass: HomeAssistant, core_client: HomeAssistantClient, counter: Counter
) -> None:
    with pytest.raises(ToolError) as exc:
        await ServiceTools(
            core_client, DeviceControlTools(core_client)
        ).ha_call_service(domain="counter", service="bump", return_response=True)

    (hint,) = _may_have_run_hints(exc)
    assert COMPONENT_INSTALL_HINT in hint
    state = hass.states.get("sensor.count")
    assert state is not None and state.state == "1"
    assert counter.calls == 1


@pytest.mark.parametrize(
    ("service", "message"),
    [
        ("fail", "upstream failed"),
        ("crash", "library bug"),
        ("invalid", "upstream rejected the value"),
    ],
)
async def test_a_response_call_that_fails_after_it_ran_is_not_sent_again(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    counter: Counter,
    service: str,
    message: str,
) -> None:
    """Core dispatched it, so the error is reported, not sent again."""
    with pytest.raises(ToolError) as exc:
        await ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        ).ha_call_service(domain="counter", service=service, return_response=True)

    assert counter.calls == 1
    state = hass.states.get("sensor.count")
    assert state is not None and state.state == "1"
    error = error_of(exc)
    assert error["code"] == "SERVICE_CALL_FAILED"
    assert message in error["message"]


async def test_a_failed_response_call_does_not_wait_for_its_target_to_change(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
) -> None:
    """The handler raised, so the wait for the target's new state could only
    run out: the error is reported at once."""

    async def _fail(call: ServiceCall) -> ServiceResponse:
        raise HomeAssistantError("upstream failed")

    hass.services.async_register(
        "test", "toggle", _fail, supports_response=SupportsResponse.OPTIONAL
    )
    hass.states.async_set("test.a", "off")

    with pytest.raises(ToolError) as exc:
        await ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        ).ha_call_service(
            domain="test", service="toggle", entity_id="test.a", return_response=True
        )

    error = error_of(exc)
    assert error["code"] == "SERVICE_CALL_FAILED"
    assert "upstream failed" in error["message"]


async def test_a_response_call_core_refuses_by_schema_reports_cores_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core checks the schema before the service runs, so nothing ran: Core's
    refusal is the error and the handler received no call."""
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
        await ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        ).ha_call_service(domain="counter", service="strict", return_response=True)

    assert error_of(exc)["code"] == "SERVICE_CALL_FAILED"
    assert calls == []
    assert _may_have_run_hints(exc) == []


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
        await ServiceTools(
            component_core_client, DeviceControlTools(component_core_client)
        ).ha_call_service(domain="counter", service="outer", return_response=True)

    assert finished == []
    error = error_of(exc)
    assert error["code"] == "SERVICE_CALL_FAILED"
    assert "returned action response" in error["message"]
