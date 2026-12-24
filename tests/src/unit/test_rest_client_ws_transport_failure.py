"""``run_ws_command`` on a real ``hass``: how each kind of failure raises.

No answer raises ``HomeAssistantConnectionError``, or
``HomeAssistantCommandNotSent`` when no connection carried the command (#1947);
Home Assistant's refusal raises ``HomeAssistantCommandError``. A command goes
out once: Home Assistant may have run it, so nothing that fails after it was
sent is sent again. Core and its WebSocket API are real; the connection is
dropped, held or refused, or the token revoked.
How ``ha_eval_template`` reads a render's verdict is in
``test_tools_utility_eval_template.py``.
"""

from __future__ import annotations

import pytest
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import HomeAssistantError

from ha_mcp.client.exceptions import TemplateRenderError
from ha_mcp.client.rest_client import (
    HomeAssistantAuthError,
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)

from ._command_faults import dropped_on, pooled_socket, received, unanswered
from ._receipt_faults import revoke

_STATES = {"type": "get_states"}


async def test_a_connection_dropped_after_core_received_the_command_raises(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """It may have run, so the error does not say it was never sent."""
    socket = await pooled_socket(core_client)

    with (
        dropped_on(hass, "get_states", socket),
        pytest.raises(HomeAssistantConnectionError) as exc,
    ):
        await core_client.run_ws_command(_STATES)

    assert not isinstance(exc.value, HomeAssistantCommandNotSent)


async def test_an_unanswered_command_raises_with_its_timeout(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An open socket that stopped answering leaves the caller as blind as a
    closed one."""
    async with unanswered(hass, "get_states", monkeypatch):
        with pytest.raises(HomeAssistantConnectionError) as exc:
            await core_client.run_ws_command(_STATES)

    assert isinstance(exc.value.__cause__, HomeAssistantCommandTimeout)


async def test_a_refused_connection_sent_nothing(
    unreachable_client: HomeAssistantClient,
) -> None:
    with pytest.raises(HomeAssistantCommandNotSent):
        await unreachable_client.run_ws_command(_STATES)


# Revoking the token closes the server socket, leaving its heartbeat timer.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_refused_token_sent_nothing_and_keeps_its_cause(
    hass: HomeAssistant, core_client: HomeAssistantClient, hass_access_token: str
) -> None:
    revoke(hass, hass_access_token)

    with pytest.raises(HomeAssistantCommandNotSent) as exc:
        await core_client.run_ws_command(_STATES)

    assert isinstance(exc.value.__cause__, HomeAssistantAuthError)


async def test_a_403_answer_raises_and_is_not_sent_again(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A service relaying an upstream 403 ran before it failed."""
    calls: list[ServiceCall] = []

    async def _relay(call: ServiceCall) -> ServiceResponse:
        calls.append(call)
        raise HomeAssistantError("upstream answered 403 Forbidden")

    hass.services.async_register(
        "counter", "relay", _relay, supports_response=SupportsResponse.OPTIONAL
    )

    with pytest.raises(HomeAssistantCommandError) as refused:
        await core_client.run_ws_command(
            {"type": "call_service", "domain": "counter", "service": "relay"}
        )

    assert len(calls) == 1
    assert "403 Forbidden" in str(refused.value)
    assert refused.value.code == "home_assistant_error"


async def test_a_render_sends_its_timeout_and_releases_its_subscription(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The template's timeout is a field of the command; the client's own wait
    is not sent. The subscription is released, or Core keeps re-rendering."""
    with received(hass, "render_template", "unsubscribe_events") as seen:
        result = await core_client.run_ws_command(
            {"type": "render_template", "template": "{{ 1 + 1 }}", "timeout": 1}
        )

    assert result["result"] == 2
    (sent,) = seen["render_template"]
    assert (sent["timeout"], sent["report_errors"]) == (1, True)
    assert "wait_timeout" not in sent
    (released,) = seen["unsubscribe_events"]
    assert released["subscription"] == sent["id"]


async def test_an_error_ends_the_render_with_the_class_named_message(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core reports the error bare and with its class; the class-named one is
    kept, and the subscription is released."""
    with (
        received(hass, "unsubscribe_events") as seen,
        pytest.raises(TemplateRenderError, match=r"^UndefinedError: "),
    ):
        await core_client.run_ws_command(
            {
                "type": "render_template",
                "template": "{{ d.split('-') }}",
                "variables": {"d": {}},
            }
        )

    assert len(seen["unsubscribe_events"]) == 1


async def test_a_render_whose_connection_drops_raises(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    socket = await pooled_socket(core_client)

    with (
        dropped_on(hass, "render_template", socket),
        pytest.raises(HomeAssistantConnectionError),
    ):
        await core_client.run_ws_command(
            {"type": "render_template", "template": "{{ 1 }}"}
        )
