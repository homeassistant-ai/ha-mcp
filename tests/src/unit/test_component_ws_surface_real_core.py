"""The ``ha_mcp_tools/*`` command surface on a real ``hass``: handshake, gate, schemas.

``component_ws`` registers the component's commands on Core's WebSocket API and
connects an admin; ``component_ws_read_only`` connects a non-admin. Every reply,
including each refusal, is Core's.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from homeassistant.components import websocket_api as core_websocket_api
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.setup import async_setup_component
from pytest_homeassistant.typing import MockHAClientWebSocket

from custom_components.ha_mcp_tools import websocket_api
from custom_components.ha_mcp_tools.const import COMPONENT_VERSION, DOMAIN
from custom_components.ha_mcp_tools.websocket_api.constants import DEFAULT_LIMIT

from ._component_core import ws_call, ws_result
from ._core_setup import set_up_tools_entry

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _registered_schema(hass: HomeAssistant, command: str) -> Any:
    """The schema Core validates ``command``'s messages with."""
    return hass.data[core_websocket_api.DOMAIN][command][1]


async def test_info_advertises_the_handshake_contract(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    """The server negotiates every component command from this one reply."""
    await hass.config.async_set_time_zone("America/New_York")

    info = await ws_result(component_ws, "ha_mcp_tools/info")

    assert info["schema_version"] == 1
    assert info["component_version"] == COMPONENT_VERSION
    assert info["capabilities"] == list(websocket_api.CAPABILITIES)
    # config_get was withdrawn before release (raw_config freshness lags the
    # config file between write and reload) — it must not be advertised.
    assert "config_get" not in info["capabilities"]
    assert info["limits"] == {"max_results": 500, "max_body_bytes": 1_000_000}
    assert info["timezone"] == "America/New_York"


def test_info_reports_the_version_hacs_installed() -> None:
    """A bump that touches manifest.json but not COMPONENT_VERSION (or the
    reverse) makes ``ha_mcp_tools/info`` report a version HACS did not
    install. That both equal the server version is the Component Version
    Gate's job in pr.yml (docs/agents/custom-component.md, Version cycle).
    """
    manifest_path = _REPO_ROOT / "custom_components" / DOMAIN / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["version"] == COMPONENT_VERSION


def _registered(hass: HomeAssistant) -> set[str]:
    return {
        name
        for name in hass.data[core_websocket_api.DOMAIN]
        if name.startswith(f"{DOMAIN}/")
    }


def test_command_names_are_unique() -> None:
    names = [command.name for command in websocket_api.COMMANDS]
    assert len(names) == len(set(names))


@pytest.mark.parametrize("entry", ["direct", "server", "tools"])
async def test_each_registration_path_serves_the_entire_surface(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    if entry == "direct":
        websocket_api.async_register_commands(hass)
    elif entry == "server":
        from ._server_entry import add_server_entry, replace_server, set_up

        replace_server(monkeypatch)
        assert await set_up(hass, add_server_entry(hass))
    else:
        await set_up_tools_entry(hass)

    expected = {f"{DOMAIN}/{command.name}" for command in websocket_api.COMMANDS}
    assert _registered(hass) == expected


async def test_stale_config_get_is_not_registered(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    assert "ha_mcp_tools/config_get" not in _registered(hass)


def test_every_capability_has_a_provider() -> None:
    for command in websocket_api.COMMANDS:
        if command.name == "info":
            assert command.capability is None
        else:
            assert command.capability


async def test_a_non_admin_is_refused_every_command(
    hass: HomeAssistant, component_ws_read_only: MockHAClientWebSocket
) -> None:
    # Observe a real read-only connection. Exercise each registered gate directly
    # so missing required request fields cannot mask a missing admin check.
    commands = hass.data[core_websocket_api.DOMAIN]
    info = "ha_mcp_tools/info"
    handler, schema = commands[info]
    spy = Mock(wraps=handler)
    core_websocket_api.async_register_command(hass, info, spy, schema)
    try:
        reply = await ws_call(component_ws_read_only, info)
    finally:
        core_websocket_api.async_register_command(hass, info, handler, schema)
    assert reply["error"]["code"] == "unauthorized"
    _, connection, message = spy.call_args.args
    for name in _registered(hass):
        with pytest.raises(Unauthorized):
            commands[name][0](hass, connection, {**message, "type": name})


@pytest.mark.parametrize(
    ("command", "params"),
    [
        ("ha_mcp_tools/info", {}),
        ("ha_mcp_tools/search", {}),
        ("ha_mcp_tools/overview", {}),
        ("ha_mcp_tools/helpers_list", {}),
        ("ha_mcp_tools/states", {"entity_ids": []}),
        ("ha_mcp_tools/blueprint_get", {"domain": "automation", "path": "x.yaml"}),
        ("ha_mcp_tools/device_get", {"device_id": "d1"}),
        ("ha_mcp_tools/device_list", {}),
        ("ha_mcp_tools/entity_enrich", {"entity_ids": []}),
        ("ha_mcp_tools/entity_aliases", {"entity_ids": []}),
        ("ha_mcp_tools/config_entries", {}),
        ("ha_mcp_tools/registry_lookup", {"entity_ids": ["light.x"]}),
        ("ha_mcp_tools/system_snapshot", {}),
        ("ha_mcp_tools/entity_lookup", {"unique_id": "x"}),
        ("ha_mcp_tools/registries", {"registries": []}),
        ("ha_mcp_tools/registry_fields", {"registry": "area", "item_id": "x"}),
        ("ha_mcp_tools/call_event", {"event_type": "probe_event"}),
        ("ha_mcp_tools/integration_search", {"search": {"query": "hue"}}),
        ("ha_mcp_tools/llm_tool_call", {"api": "assist", "tool": "x", "args": {}}),
        ("ha_mcp_tools/hidden_entities", {"visibility": {}}),
        ("ha_mcp_tools/exposure_settings", {}),
        ("ha_mcp_tools/sensor_option_check", {"entity_id": "sensor.x", "options": {}}),
    ],
)
async def test_an_admin_can_read_component_results(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    command: str,
    params: dict[str, Any],
) -> None:
    # Every install has Core's config integration, whose registry commands the
    # registry_fields read names the fields of.
    assert await async_setup_component(hass, "config", {})
    # exposure_settings reads the store of Core's homeassistant integration.
    assert await async_setup_component(hass, "homeassistant", {})
    result = await ws_result(component_ws, command, **params)

    assert isinstance(result, dict)


@pytest.mark.parametrize(
    ("command", "params", "defaults"),
    [
        (
            "ha_mcp_tools/search",
            {"query": "kitchen"},
            {
                "exact": True,
                "include_hidden": True,
                "include_config": False,
                "limit": DEFAULT_LIMIT,
                "offset": 0,
            },
        ),
        (
            "ha_mcp_tools/overview",
            {},
            {"include_notifications": True, "include_repairs": True},
        ),
        ("ha_mcp_tools/helpers_list", {}, {"include_flow_helpers": True}),
        # Device-only reads stay minimal.
        ("ha_mcp_tools/device_get", {"device_id": "d1"}, {"include_entities": False}),
        (
            "ha_mcp_tools/system_snapshot",
            {},
            {
                "include_states": True,
                "include_entities": True,
                "include_issues": True,
                "include_config_entries": True,
            },
        ),
    ],
)
async def test_omitted_options_take_their_documented_defaults(
    hass: HomeAssistant,
    component_ws: MockHAClientWebSocket,
    command: str,
    params: dict[str, Any],
    defaults: dict[str, Any],
) -> None:
    validated = _registered_schema(hass, command)({"id": 1, "type": command, **params})

    assert {key: validated[key] for key in defaults} == defaults


async def test_search_adds_no_result_fields_the_caller_did_not_ask_for(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    validated = _registered_schema(hass, "ha_mcp_tools/search")(
        {"id": 1, "type": "ha_mcp_tools/search"}
    )

    assert "result_fields" not in validated


async def test_config_entries_lists_everything_without_a_filter(
    hass: HomeAssistant, component_ws: MockHAClientWebSocket
) -> None:
    schema = _registered_schema(hass, "ha_mcp_tools/config_entries")

    assert schema({"id": 1, "type": "ha_mcp_tools/config_entries"}) == {
        "id": 1,
        "type": "ha_mcp_tools/config_entries",
        "include_subentry_data": False,
    }


@pytest.mark.parametrize(
    ("command", "params"),
    [
        ("ha_mcp_tools/search", {"result_fields": ["is_group", "member_entity_ids"]}),
        ("ha_mcp_tools/states", {"entity_ids": ["light.a", "light.b"]}),
        ("ha_mcp_tools/blueprint_get", {"domain": "script", "path": "user/x.yaml"}),
        ("ha_mcp_tools/device_get", {"device_id": "d1", "include_entities": True}),
        ("ha_mcp_tools/config_entries", {"domain": "mqtt"}),
        # The server's integration_type filter; Core would refuse an unknown key.
        ("ha_mcp_tools/config_entries", {"type_filter": ["hub"]}),
        ("ha_mcp_tools/registry_lookup", {"entity_ids": ["light.a"]}),
        ("ha_mcp_tools/registry_lookup", {"config_entry_id": "cfg1"}),
        ("ha_mcp_tools/registry_lookup", {"config_entry_ids": ["cfg1", "cfg2"]}),
        (
            "ha_mcp_tools/registry_lookup",
            {
                "unique_ids": ["a"],
                "domain": "input_boolean",
                "platform": "input_boolean",
            },
        ),
        ("ha_mcp_tools/entity_lookup", {"unique_id": "abc", "platform": "zha"}),
        (
            "ha_mcp_tools/registries",
            {"registries": ["area", "category"], "category_scopes": ["automation"]},
        ),
    ],
)
async def test_well_formed_parameters_are_accepted(
    component_ws: MockHAClientWebSocket, command: str, params: dict[str, Any]
) -> None:
    reply = await ws_call(component_ws, command, **params)

    assert reply["success"] is True, reply


@pytest.mark.parametrize(
    ("command", "params"),
    [
        ("ha_mcp_tools/search", {"limit": 0}),
        ("ha_mcp_tools/search", {"offset": -1}),
        ("ha_mcp_tools/search", {"search_types": ["bogus"]}),
        ("ha_mcp_tools/search", {"exact": "yes"}),
        ("ha_mcp_tools/search", {"result_fields": ["hue_type"]}),
        ("ha_mcp_tools/overview", {"include_notifications": "yes"}),
        ("ha_mcp_tools/helpers_list", {"helper_types": "template"}),
        ("ha_mcp_tools/helpers_list", {"include_flow_helpers": "yes"}),
        ("ha_mcp_tools/states", {}),
        ("ha_mcp_tools/states", {"entity_ids": "light.a"}),
        ("ha_mcp_tools/states", {"entity_ids": [1, 2]}),
        ("ha_mcp_tools/blueprint_get", {"path": "x.yaml"}),
        ("ha_mcp_tools/blueprint_get", {"domain": "automation"}),
        ("ha_mcp_tools/device_get", {}),
        ("ha_mcp_tools/device_get", {"device_id": 5}),
        ("ha_mcp_tools/device_get", {"device_id": "d1", "include_entities": "yes"}),
        ("ha_mcp_tools/device_list", {"area_id": "x"}),
        ("ha_mcp_tools/config_entries", {"entry_id": 5}),
        ("ha_mcp_tools/config_entries", {"domain": 5}),
        ("ha_mcp_tools/config_entries", {"bogus": "x"}),
        ("ha_mcp_tools/config_entries", {"type_filter": "hub"}),
        # Exclusive: both targets at once.
        (
            "ha_mcp_tools/registry_lookup",
            {"entity_ids": ["light.a"], "config_entry_id": "c1"},
        ),
        ("ha_mcp_tools/registry_lookup", {"entity_ids": "light.a"}),
        ("ha_mcp_tools/registry_lookup", {"config_entry_id": 5}),
        (
            "ha_mcp_tools/registry_lookup",
            {"config_entry_ids": ["c1"], "config_entry_id": "c1"},
        ),
        (
            "ha_mcp_tools/registry_lookup",
            {
                "unique_ids": ["a"],
                "entity_ids": ["light.a"],
                "domain": "light",
                "platform": "x",
            },
        ),
        # Inclusive: Core's key is domain and platform together.
        ("ha_mcp_tools/registry_lookup", {"unique_ids": ["a"], "domain": "light"}),
        ("ha_mcp_tools/registry_lookup", {"config_entry_ids": "c1"}),
        ("ha_mcp_tools/system_snapshot", {"include_states": "yes"}),
        ("ha_mcp_tools/entity_lookup", {}),
        ("ha_mcp_tools/entity_lookup", {"unique_id": 5}),
        ("ha_mcp_tools/entity_lookup", {"unique_id": "a", "domain": 5}),
        ("ha_mcp_tools/registries", {}),
        ("ha_mcp_tools/registries", {"registries": ["bogus"]}),
        ("ha_mcp_tools/registries", {"registries": "area"}),
        (
            "ha_mcp_tools/registries",
            {"registries": ["area"], "category_scopes": "automation"},
        ),
        ("ha_mcp_tools/registry_fields", {}),
        ("ha_mcp_tools/registry_fields", {"registry": "zone", "item_id": "x"}),
        ("ha_mcp_tools/registry_fields", {"registry": "area", "item_id": 5}),
    ],
)
async def test_malformed_parameters_are_refused_before_the_handler(
    component_ws: MockHAClientWebSocket, command: str, params: dict[str, Any]
) -> None:
    reply = await ws_call(component_ws, command, **params)

    assert reply["success"] is False
    assert reply["error"]["code"] == "invalid_format"
