"""ha_call_service places a service's response data once (issue #2085).

Without the component a call is Core's REST POST, whose answer lists the
changed states and, when asked for, the response data; ``service_response``
appears exactly once, at the top level. With the component, a call asking for
a response lists the states written under its context the same way.

Every reply below is Core's own: a test service registered on the real
``hass`` changes states under the call's context and returns response data.
Core's own ``light`` services take no response request, so the confirmable
call is the test's own ``test.turn_on`` on ``test.x``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.util.json import JsonValueType

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_service import ServiceTools

from ._llm_api_helpers import set_up_core_apis

TARGET = "test.x"
SHELL_RESPONSE: dict[str, JsonValueType] = {
    "stdout": "abc",
    "stderr": "",
    "returncode": 0,
}


def _occurrences(response: dict[str, Any], needle: str) -> int:
    """Count *needle* in the response payload, ignoring ``warnings`` prose."""
    payload = {k: v for k, v in response.items() if k != "warnings"}
    return json.dumps(payload).count(needle)


def _register_echo(hass: HomeAssistant, *changed: str) -> None:
    """``test.echo``: turns each of ``changed`` on and answers SHELL_RESPONSE.

    ``echo`` is not a state-changing service name, so ``ha_call_service``
    takes the REST path without waiting for a state change.
    """

    async def echo(call: ServiceCall) -> ServiceResponse:
        for entity_id in changed:
            hass.states.async_set(
                entity_id, "on", {"brightness": 10}, context=call.context
            )
        return dict(SHELL_RESPONSE)

    hass.services.async_register(
        "test", "echo", echo, supports_response=SupportsResponse.OPTIONAL
    )


@pytest.fixture(autouse=True)
async def core_apis(hass: HomeAssistant) -> None:
    await set_up_core_apis(hass)


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> ServiceTools:
    return ServiceTools(core_client, None)


@pytest.mark.parametrize("verbose", [False, True], ids=["compact", "verbose"])
async def test_without_the_component_the_post_lists_its_states_and_response_once(
    hass: HomeAssistant, tools: ServiceTools, verbose: bool
) -> None:
    """Core's REST POST answers the changed states and the response; the
    response appears once, top level, and verbose does not repeat it."""
    _register_echo(hass, "light.x")

    response = await tools.ha_call_service(
        domain="test", service="echo", return_response=True, verbose=verbose
    )

    assert response["service_response"] == SHELL_RESPONSE
    assert [record["entity_id"] for record in response["result"]] == ["light.x"]
    assert _occurrences(response, "stdout") == 1, response
    assert "warnings" not in response, response


async def test_the_component_returns_a_confirmed_calls_response_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The component route carries Core's response data once and the context id;
    no changed-state list is produced."""

    async def turn_on(call: ServiceCall) -> ServiceResponse:
        hass.states.async_set(TARGET, "on", {"brightness": 10})
        return dict(SHELL_RESPONSE)

    hass.states.async_set(TARGET, "off")
    hass.services.async_register(
        "test", "turn_on", turn_on, supports_response=SupportsResponse.OPTIONAL
    )

    response = await ServiceTools(component_core_client, None).ha_call_service(
        domain="test", service="turn_on", entity_id=TARGET, return_response=True
    )

    assert response["service_response"] == SHELL_RESPONSE
    assert response["context_id"]
    assert response["context"] == {"id": response["context_id"]}
    assert response["verified_state"] == "on"
    (record,) = response["result"]
    assert (record["entity_id"], record["state"]) == (TARGET, "on")
    assert "context" not in record
    assert "last_changed" not in record
    assert _occurrences(response, "stdout") == 1, response
    assert "warnings" not in response, response


async def test_a_target_reported_again_after_its_write_still_confirms(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A repeated report moves only ``last_reported`` on the same state; the
    call still succeeds and returns Core's response once."""

    async def turn_on(call: ServiceCall) -> ServiceResponse:
        for reported_at in (1_800_000_000.0, 1_800_000_060.0):
            hass.states.async_set(
                TARGET,
                "on",
                {"brightness": 10},
                context=call.context,
                timestamp=reported_at,
            )
        return dict(SHELL_RESPONSE)

    hass.states.async_set(TARGET, "off")
    hass.services.async_register(
        "test", "turn_on", turn_on, supports_response=SupportsResponse.OPTIONAL
    )

    response = await ServiceTools(component_core_client, None).ha_call_service(
        domain="test", service="turn_on", entity_id=TARGET, return_response=True
    )

    assert [record["entity_id"] for record in response["result"]] == [TARGET]
    assert response["verified_state"] == "on"
    assert response["service_response"] == SHELL_RESPONSE
    assert _occurrences(response, "stdout") == 1, response


async def test_verbose_on_the_component_route_keeps_the_response_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Verbose is a legacy-route projection; the component route still returns
    Core's response once and confirms the single target."""

    async def turn_on(call: ServiceCall) -> ServiceResponse:
        for level in (10, 200):
            hass.states.async_set(
                TARGET, "on", {"brightness": level}, context=call.context
            )
        return dict(SHELL_RESPONSE)

    hass.states.async_set(TARGET, "off")
    hass.services.async_register(
        "test", "turn_on", turn_on, supports_response=SupportsResponse.OPTIONAL
    )

    response = await ServiceTools(component_core_client, None).ha_call_service(
        domain="test",
        service="turn_on",
        entity_id=TARGET,
        return_response=True,
        verbose=True,
    )

    levels = [r["attributes"]["brightness"] for r in response["result"]]
    assert levels == [10, 200]
    assert response["verified_state"] == "on"
    assert response["service_response"] == SHELL_RESPONSE
    assert _occurrences(response, "stdout") == 1, response


@pytest.mark.parametrize("verbose", [False, True], ids=["compact", "verbose"])
async def test_the_component_returns_an_unconfirmed_calls_response_once(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, verbose: bool
) -> None:
    """A call with no target to confirm still returns Core's response once,
    with no changed-state list and no install hint."""
    _register_echo(hass, "light.x", "light.y")

    response = await ServiceTools(component_core_client, None).ha_call_service(
        domain="test", service="echo", return_response=True, verbose=verbose
    )

    assert response["service_response"] == SHELL_RESPONSE
    assert response["context_id"]
    assert sorted(r["entity_id"] for r in response["result"]) == [
        "light.x",
        "light.y",
    ]
    assert _occurrences(response, "stdout") == 1, response
    assert "warnings" not in response, response


async def test_return_response_false_has_no_service_response_key(
    hass: HomeAssistant, tools: ServiceTools
) -> None:
    """Without return_response Core answers a plain changed-states list."""
    _register_echo(hass, "light.x")

    response = await tools.ha_call_service(domain="test", service="echo")

    assert "service_response" not in response
    assert [record["entity_id"] for record in response["result"]] == ["light.x"]


@pytest.fixture
async def hanging_service(hass: HomeAssistant) -> Any:
    """``test.hang``: answers only once the test releases it."""
    release = asyncio.Event()

    async def hang(call: ServiceCall) -> ServiceResponse:
        await release.wait()
        return dict(SHELL_RESPONSE)

    hass.services.async_register(
        "test", "hang", hang, supports_response=SupportsResponse.OPTIONAL
    )
    try:
        yield release
    finally:
        release.set()
        await hass.async_block_till_done()


async def test_timed_out_call_still_emits_the_requested_key(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    hanging_service: asyncio.Event,
) -> None:
    """A timed-out call must not be the one shape missing service_response.

    The reply never arrived, so the value is necessarily null, and that null
    proves nothing: the response carries the ambiguity warning.
    """
    # The server's client with a one-second request timeout, so Core's
    # unanswered call times out in the client as it would on a slow install.
    impatient = HomeAssistantClient(
        base_url=core_client.base_url,
        token=core_client.token,
        timeout=1,
        verify_ssl=False,
    )
    try:
        response = await ServiceTools(impatient, None).ha_call_service(
            domain="test", service="hang", return_response=True
        )
    finally:
        await impatient.close()

    assert response["partial"] is True
    assert "service_response" in response
    assert response["service_response"] is None
    assert any("does NOT prove" in w for w in response["warnings"]), response
