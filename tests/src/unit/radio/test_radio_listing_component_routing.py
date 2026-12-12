"""The config entries ``ha_manage_radio``'s listing reads, over the config_entries gate.

When the component advertises ``config_entries`` the domain-scoped read rides
one ``ha_mcp_tools/config_entries`` frame (shared ``fetch_config_entries``);
otherwise Core's ``config_entries/get`` answers. These pin the seam:
component-hit (no legacy read), legacy fallback on no-caps, ``unknown_command``
→ invalidate caps + legacy, an establish failure → legacy, Core's rows passed
through, and an integration with no entry.

Every reply is real Core's: the server's client on a real ``hass``, with the
component's commands registered where the component is installed.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.websocket_api.const import DOMAIN as WS_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from ha_mcp.tools import component_config_entries
from ha_mcp.tools.component_api import get_component_caps
from ha_mcp.tools.tools_radio import RadioTools

from .._client_spies import routing_spies

WS_CONFIG_ENTRIES = "ha_mcp_tools/config_entries"


async def _zwave_entry(hass: HomeAssistant) -> None:
    """Core's config entries API, holding one ``zwave_js`` entry."""
    assert await async_setup_component(hass, "config", {})
    MockConfigEntry(
        domain="zwave_js",
        entry_id="cfg-zwave",
        title="Title zwave_js",
        state=ConfigEntryState.LOADED,
    ).add_to_hass(hass)


async def _socket(client: HomeAssistantClient) -> HomeAssistantWebSocketClient:
    return await websocket_manager.get_client(
        url=client.base_url, token=client.token, verify_ssl=False
    )


async def _entries(client: HomeAssistantClient) -> list[dict[str, Any]]:
    """The listing's zwave_js entries, read through the tool."""
    listing = await RadioTools(client).ha_manage_radio(radio="zwave")
    rows: list[dict[str, Any]] = listing["entries"]["zwave_js"]
    return rows


def _ids(rows: list[dict[str, Any]]) -> list[str]:
    return [row["entry_id"] for row in rows]


def _legacy_dumps(legacy: AsyncMock) -> int:
    return sum(
        1
        for call in legacy.call_args_list
        if call.args[0].get("type") == "config_entries/get"
    )


def _entries_calls(component: AsyncMock) -> list[Any]:
    return [
        call for call in component.call_args_list if call.args[0] == WS_CONFIG_ENTRIES
    ]


async def test_listing_entries_served_by_component(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The domain read rides one config_entries frame; the legacy dump never runs."""
    await _zwave_entry(hass)
    socket = await _socket(component_core_client)

    with routing_spies(component_core_client, socket) as (legacy, component):
        rows = await _entries(component_core_client)

    assert _ids(rows) == ["cfg-zwave"]
    assert _legacy_dumps(legacy) == 0
    calls = _entries_calls(component)
    assert len(calls) == 1
    assert calls[0].kwargs["domain"] == "zwave_js"


async def test_listing_entries_capsless_use_legacy_read(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Without the component, Core rejects its info probe: legacy dump."""
    await _zwave_entry(hass)
    socket = await _socket(core_client)

    with routing_spies(core_client, socket) as (legacy, component):
        rows = await _entries(core_client)

    assert _ids(rows) == ["cfg-zwave"]
    assert _legacy_dumps(legacy) == 1
    assert not _entries_calls(component)


@pytest.mark.legacy_component_fallback
async def test_listing_entries_unknown_command_invalidates_and_falls_back(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Caps cached from a component that has since lost the command."""
    await _zwave_entry(hass)
    caps = await get_component_caps(component_core_client)
    assert caps is not None
    # A downgraded component: Core no longer knows the command and answers
    # unknown_command itself.
    hass.data[WS_DOMAIN].pop(WS_CONFIG_ENTRIES)
    invalidated = MagicMock(wraps=component_config_entries.invalidate_caps)
    monkeypatch.setattr(component_config_entries, "invalidate_caps", invalidated)
    socket = await _socket(component_core_client)

    with routing_spies(component_core_client, socket) as (legacy, _component):
        rows = await _entries(component_core_client)

    assert _ids(rows) == ["cfg-zwave"]
    assert _legacy_dumps(legacy) == 1
    invalidated.assert_called_once_with(component_core_client)


@pytest.mark.legacy_component_fallback
async def test_listing_entries_establish_failure_falls_back_to_legacy(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A WS establish failure after caps cached → legacy dump.

    The config_entries legacy path is the ``send_websocket_message`` bridge, which
    acquires the pooled socket again itself, so the establish failure must route
    to legacy.
    """
    await _zwave_entry(hass)
    assert await get_component_caps(component_core_client) is not None

    with (
        patch.object(
            component_config_entries,
            "get_websocket_client",
            AsyncMock(side_effect=HomeAssistantConnectionError("WS establish failed")),
        ),
        patch.object(
            component_core_client,
            "send_websocket_message",
            wraps=component_core_client.send_websocket_message,
        ) as legacy,
    ):
        rows = await _entries(component_core_client)

    assert _ids(rows) == ["cfg-zwave"]
    assert _legacy_dumps(legacy) == 1


async def test_listing_passes_cores_entry_rows_through(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A controller in setup retry keeps Core's state and reason in the row."""
    assert await async_setup_component(hass, "config", {})
    MockConfigEntry(
        domain="zwave_js",
        entry_id="cfg-retry",
        title="Second controller",
        state=ConfigEntryState.SETUP_RETRY,
        reason="Failed to connect: Server disconnected",
    ).add_to_hass(hass)

    [row] = await _entries(component_core_client)

    assert row["state"] == "setup_retry"
    assert row["reason"] == "Failed to connect: Server disconnected"
    assert row["domain"] == "zwave_js"


async def test_listing_with_no_entry_lists_none(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Component serves an authoritative empty entries list; no legacy read."""
    assert await async_setup_component(hass, "config", {})
    socket = await _socket(component_core_client)

    with routing_spies(component_core_client, socket) as (legacy, component):
        rows = await _entries(component_core_client)

    assert rows == []
    assert _legacy_dumps(legacy) == 0
    assert len(_entries_calls(component)) == 1
