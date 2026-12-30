"""What the client's state reads return, and what they raise.

``get_states`` hands Core's list through unchanged. A read that got no answer,
or one a gateway in front of Core answered with something that is not JSON,
raises: callers that verify something against the states must fail closed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantClient,
    HomeAssistantConnectionError,
)

from ._command_faults import HELD_WAIT_S, unanswered
from ._gateway import Gateway
from ._gateway import gateway as gateway
from ._gateway import gateway_client as gateway_client


async def test_get_states_passes_through_a_real_list(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """The overwhelmingly common, correct case: unchanged."""
    hass.states.async_set("light.one", "on")

    result = await core_client.get_states()

    assert [state["entity_id"] for state in result] == ["light.one"]
    assert result == [json.loads(s.as_dict_json) for s in hass.states.async_all()]


async def test_get_states_passes_through_a_genuinely_empty_list(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """A ``hass`` with no entities answers ``[]``, which is no failure."""
    assert hass.states.async_all() == []

    result = await core_client.get_states()

    assert result == []


async def test_get_states_raises_when_the_connection_drops(
    gateway: Gateway, gateway_client: HomeAssistantClient
) -> None:
    """An unanswered read must not pass as "zero entities"."""
    gateway.drops = {"get_states"}

    with pytest.raises(HomeAssistantConnectionError):
        await gateway_client.get_states()


@pytest.mark.parametrize(
    ("command", "read"),
    [
        ("get_config", HomeAssistantClient.get_config),
        ("get_states", HomeAssistantClient.get_states),
        ("get_services", HomeAssistantClient.get_services),
        ("config_entries/get", HomeAssistantClient.list_config_entries),
    ],
)
async def test_an_unanswered_read_ends_at_the_configured_timeout(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    read: Callable[[HomeAssistantClient], Awaitable[Any]],
) -> None:
    """``HA_TIMEOUT``, not the WebSocket client's own default, is the wait."""
    assert await async_setup_component(hass, "config", {})
    monkeypatch.setattr(core_client, "timeout", HELD_WAIT_S / 10)

    async with unanswered(hass, command, monkeypatch):
        async with asyncio.timeout(HELD_WAIT_S / 2):
            with pytest.raises(HomeAssistantConnectionError):
                await read(core_client)


_UNREADABLE_BODIES = pytest.mark.parametrize(
    "body", [b"<html>proxy login</html>", b"\x80 not utf-8"], ids=["html", "not-utf8"]
)


@_UNREADABLE_BODIES
async def test_a_read_reply_that_is_not_json_is_an_error_not_an_empty_result(
    gateway: Gateway, gateway_client: HomeAssistantClient, body: bytes
) -> None:
    """``{}`` would pass as an entity's config, e.g. in a pre-write backup."""
    gateway.pages = [body]

    with pytest.raises(HomeAssistantAPIError):
        await gateway_client.get_entity_state("light.one")

    assert gateway.requests == ["GET /api/states/light.one"]


@_UNREADABLE_BODIES
async def test_a_write_reply_that_is_not_json_counts_as_accepted(
    gateway: Gateway, gateway_client: HomeAssistantClient, body: bytes
) -> None:
    """The write may have run; reporting it as failed invites a retry that
    repeats it, so the caller gets the empty result and verifies state."""
    gateway.pages = [body]

    assert await gateway_client.fire_event("ha_mcp_probe") == {}
    assert gateway.requests == ["POST /api/events/ha_mcp_probe"]
