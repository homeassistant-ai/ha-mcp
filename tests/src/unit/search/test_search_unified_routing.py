"""Search modes use the component without exposing legacy-only tuning.

``ha_search`` runs on the server's own client against a real ``hass`` that
also answers ``ha_mcp_tools/*``, so the component's capabilities, search and
location resolution are the real handlers.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)

from .._search_tool import _build_ha_search, _setup_visibility_disabled


@contextmanager
def _routes(
    client: HomeAssistantClient, component_socket: HomeAssistantWebSocketClient
) -> Iterator[tuple[AsyncMock, AsyncMock, AsyncMock]]:
    """Spies on the three routes a search can take; each calls through."""
    with (
        patch.object(client, "get_states", wraps=client.get_states) as states,
        patch.object(client, "run_ws_command", wraps=client.run_ws_command) as legacy,
        patch.object(
            component_socket, "send_command", wraps=component_socket.send_command
        ) as component,
    ):
        yield states, legacy, component


def _searches(component: AsyncMock) -> list[Mapping[str, Any]]:
    return [
        call.kwargs
        for call in component.call_args_list
        if call.args[0] == "ha_mcp_tools/search"
    ]


@pytest.mark.parametrize(
    ("arguments", "mode"),
    [
        ({"domain_filter": "light"}, "domain_listing"),
        ({"state_filter": "on"}, "state_listing"),
        ({"area_filter": "Kitchen"}, "area_only"),
        ({"area_filter": " Kitchen "}, "area_only"),
        ({"query": "kitchen", "area_filter": "Kitchen"}, "area_filtered_query"),
    ],
)
async def test_unified_component_serves_listings_and_locations(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    area_registry: ar.AreaRegistry,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    mode: str,
) -> None:
    _setup_visibility_disabled(tmp_path, monkeypatch)
    kitchen = area_registry.async_create("Kitchen")
    entry = entity_registry.async_get_or_create(
        "light", "test", "kitchen-light", suggested_object_id="kitchen"
    )
    entity_registry.async_update_entity(entry.entity_id, area_id=kitchen.id)
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})

    socket = await websocket_manager.get_client(
        url=component_core_client.base_url,
        token=component_core_client.token,
        verify_ssl=False,
    )
    with _routes(component_core_client, socket) as (states, legacy, component):
        response = await _build_ha_search(component_core_client)(**arguments)

    assert response["entities"][0]["entity_id"] == "light.kitchen"
    assert response["search_type"] == mode
    # One component search and nothing else: no state read, no legacy command.
    states.assert_not_called()
    legacy.assert_not_called()
    searches = _searches(component)
    assert len(searches) == 1
    assert searches[0]["search_types"] == ["entity"]
    if "area_filter" in arguments:
        assert response["area_filter"] == arguments["area_filter"].strip()
        assert response["area_names"] == ["Kitchen"]


@pytest.mark.parametrize(
    ("arguments", "command", "expected"),
    [
        ({}, "search", (20, 30)),
        ({"search_timeout": 60}, "search", (60, 70)),
        ({"search_timeout": 60, "reply_timeout": 61}, "search", (60, 61)),
        ({"registry_type": "area", "reply_timeout": 45}, "name_search", (None, 45)),
    ],
)
async def test_the_server_waits_longer_than_the_search_may_take(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    arguments: dict[str, Any],
    command: str,
    expected: tuple[int | None, int],
) -> None:
    """Otherwise a stopped search loses what Core found, too."""
    _setup_visibility_disabled(tmp_path, monkeypatch)
    for domain in ("llm", "search"):
        assert await async_setup_component(hass, domain, {})
    socket = await websocket_manager.get_client(
        url=component_core_client.base_url,
        token=component_core_client.token,
        verify_ssl=False,
    )
    with _routes(component_core_client, socket) as (_states, _legacy, component):
        await _build_ha_search(component_core_client)(query="light", **arguments)

    (sent,) = [
        call.kwargs
        for call in component.call_args_list
        if call.args[0] == f"ha_mcp_tools/{command}"
    ]
    assert (sent.get("search_timeout"), sent["_wait_timeout"]) == expected


async def test_a_wait_shorter_than_the_search_is_refused(
    component_core_client: HomeAssistantClient,
) -> None:
    with pytest.raises(ToolError, match="longer than search_timeout"):
        await _build_ha_search(component_core_client)(
            query="light", search_timeout=30, reply_timeout=30
        )


async def test_explicit_config_pin_explains_skipped_entities(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_visibility_disabled(tmp_path, monkeypatch)
    assert await async_setup_component(hass, "automation", {})

    response = await _build_ha_search(component_core_client)(
        query="sensi", domain_filter="switch", search_types=["automation"]
    )

    assert response["entities"] == []
    assert any("entity search skipped" in warning for warning in response["warnings"])


async def test_unified_component_large_dashboard_window_is_serviceable(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup_visibility_disabled(tmp_path, monkeypatch)
    assert await async_setup_component(hass, "automation", {})
    assert await async_setup_component(hass, "lovelace", {})

    socket = await websocket_manager.get_client(
        url=component_core_client.base_url,
        token=component_core_client.token,
        verify_ssl=False,
    )
    with _routes(component_core_client, socket) as (states, _legacy, component):
        response = await _build_ha_search(component_core_client)(
            query="kitchen",
            search_types=["automation", "dashboard"],
            limit=100,
            offset=600,
            exact_match=True,
            include_hidden=True,
        )

    # A window past the 500-result ceiling is still served, with no
    # component-failure fallback warning and no partial dashboards leg.
    assert response["success"] is True
    assert not response.get("partial")
    assert not any("legacy path" in w for w in response.get("warnings", []))
    # The component served it: its search command ran and no state was read.
    assert _searches(component)
    states.assert_not_called()


async def test_a_renamed_helper_is_found_under_its_current_name_and_id(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core keeps the name and id a helper was created with in its storage
    (#1794)."""
    _setup_visibility_disabled(tmp_path, monkeypatch)
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": {"quokka": {"name": "Quokka porch"}}}
    )
    entity_registry.async_update_entity(
        "input_boolean.quokka",
        name="Wombat gate",
        new_entity_id="input_boolean.wombat_gate",
    )
    await hass.async_block_till_done()

    result = await _build_ha_search(component_core_client)(
        query="wombat gate", search_types=["helper"]
    )

    (helper,) = result["helpers"]
    assert helper["entity_id"] == "input_boolean.wombat_gate"
    assert helper["name"] == "Wombat gate"
    assert helper["match_in_name"] is True
