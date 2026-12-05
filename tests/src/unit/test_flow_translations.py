"""Home Assistant's own flow strings, as the frontend reads them.

The reads go through ``core_client`` to a real ``hass`` that answers
``frontend/get_translations`` with Core's own handler, so every string and
error reply is Core's.
"""

from __future__ import annotations

import contextlib
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import websocket_api
from homeassistant.components.frontend import websocket_get_translations
from homeassistant.core import HomeAssistant
from homeassistant.helpers.translation import async_get_translations
from pytest_homeassistant.common import (
    MockModule,
    mock_integration,
)

from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.flow_translations import fetch_flow_strings, flow_text

_ABORT = "component.sun.config.abort.single_instance_allowed"
_NOT_SUPPORTED = "component.demo.config.abort.not_supported"


_STRINGS = {
    _ABORT: "Only one.",
    "component.demo.options.error.cannot_connect": "Cannot reach {host}:{port}.",
    _NOT_SUPPORTED: "{model} is not supported by {integration}.",
}


@pytest.mark.parametrize(
    ("domain", "key", "placeholders", "expected"),
    [
        ("sun", "config.abort.single_instance_allowed", None, "Only one."),
        (
            "demo",
            "options.error.cannot_connect",
            {"host": "10.0.0.2", "port": "8080"},
            "Cannot reach 10.0.0.2:8080.",
        ),
        ("sun", "config.abort.unknown", None, None),
        ("demo", "config.abort.single_instance_allowed", None, None),  # other domain
        (
            "demo",
            "config.abort.not_supported",
            {"model": "X1"},
            "X1 is not supported by {integration}.",
        ),
    ],
)
def test_flow_text(
    domain: str, key: str, placeholders: dict[str, str] | None, expected: str | None
) -> None:
    assert flow_text(_STRINGS, domain, key, placeholders) == expected


@pytest.fixture
def translations(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """``core_client`` on a ``hass`` that answers ``frontend/get_translations``.

    The frontend integration cannot be set up here (its web assets are not
    installed), so only Core's own translations command is registered.
    """
    websocket_api.async_register_command(hass, websocket_get_translations)
    return core_client


@pytest.mark.asyncio
async def test_fetch_flow_strings_sends_one_english_request(
    hass: HomeAssistant, translations: HomeAssistantClient
) -> None:
    with patch.object(
        translations,
        "send_websocket_message",
        wraps=translations.send_websocket_message,
    ) as sent:
        strings = await fetch_flow_strings(translations, "sun", "config")

    assert strings
    assert strings == await async_get_translations(hass, "en", "config", ["sun"])
    sent.assert_awaited_once_with(
        {
            "type": "frontend/get_translations",
            "language": "en",
            "category": "config",
            "integration": ["sun"],
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "connected",
    [
        pytest.param(False, id="call-fails"),
        pytest.param(True, id="core-error"),
    ],
)
async def test_fetch_flow_strings_is_none_when_unreadable(
    core_client: HomeAssistantClient, connected: bool
) -> None:
    # None, not {}: a failed read must stay distinguishable from no strings.
    # Connected, Core answers unknown_command: nothing registered the command.
    no_answer = (
        contextlib.nullcontext()
        if connected
        else patch.object(
            core_client,
            "send_websocket_message",
            AsyncMock(side_effect=HomeAssistantConnectionError("ws down")),
        )
    )
    with no_answer:
        assert await fetch_flow_strings(core_client, "sun", "config") is None


@pytest.mark.asyncio
async def test_fetch_flow_strings_is_empty_when_core_has_no_strings(
    hass: HomeAssistant, translations: HomeAssistantClient
) -> None:
    # An integration that ships no translations.
    mock_integration(hass, MockModule("flow_strings_none"))

    assert await fetch_flow_strings(translations, "flow_strings_none", "config") == {}
