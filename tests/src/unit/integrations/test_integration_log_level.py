"""Integration log levels through ha_set_integration(log_level=...).

Core's ``logger`` integration answers ``logger/integration_log_level``; the
tool reaches it through the server's own client.
"""

import json
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_integrations import IntegrationTools


@pytest.fixture
async def client(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """The client on a ``hass`` with the logger and a ``zha`` entry ``abc123``."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "logger", {})
    MockConfigEntry(domain="zha", entry_id="abc123").add_to_hass(hass)
    return core_client


@pytest.mark.unit
@pytest.mark.parametrize(("level", "sent"), [("DEBUG", "DEBUG"), ("DEFAULT", "NOTSET")])
async def test_sets_level_like_the_integration_page(
    client: HomeAssistantClient, level: str, sent: str
) -> None:
    with patch.object(
        client, "send_websocket_message", wraps=client.send_websocket_message
    ) as ws:
        result = await IntegrationTools(client).ha_set_integration(
            domain="zha", log_level=level
        )

    ws.assert_awaited_once_with(
        {
            "type": "logger/integration_log_level",
            "integration": "zha",
            "level": sent,
            "persistence": "once",
        }
    )
    assert result["action"] == "set_log_level"
    assert result["domain"] == "zha"
    assert result["log_level"] == level
    # NOTSET clears the override; it does not restore a configuration.yaml level.
    assert ("inherited" in result["note"]) is (level == "DEFAULT")


@pytest.mark.unit
async def test_entry_id_resolves_to_its_domain(client: HomeAssistantClient) -> None:
    with (
        patch.object(
            client, "get_config_entry", wraps=client.get_config_entry
        ) as get_entry,
        patch.object(
            client, "send_websocket_message", wraps=client.send_websocket_message
        ) as ws,
    ):
        result = await IntegrationTools(client).ha_set_integration(
            entry_id="abc123", log_level="INFO"
        )

    get_entry.assert_awaited_once_with("abc123")
    assert ws.await_args is not None
    assert ws.await_args.args[0]["integration"] == "zha"
    assert result["domain"] == "zha"


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"domain": "zha", "entry_id": "abc123"},
        {"domain": "zha", "config": {"x": 1}},
        {"domain": "zha", "flow_id": "f1"},
        {"domain": "zha", "menu_choice": "advanced"},
        {"domain": "zha", "abort": True},
        {"entry_id": "abc123", "enabled": False},
        {"entry_id": "abc123", "reconfigure": True},
    ],
)
async def test_rejects_other_modes(
    client: HomeAssistantClient, kwargs: dict[str, Any]
) -> None:
    with (
        patch.object(
            client, "send_websocket_message", wraps=client.send_websocket_message
        ) as ws,
        pytest.raises(ToolError) as exc_info,
    ):
        await IntegrationTools(client).ha_set_integration(log_level="DEBUG", **kwargs)

    error = json.loads(str(exc_info.value))["error"]
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    ws.assert_not_called()


@pytest.mark.unit
async def test_unknown_integration_is_not_found(client: HomeAssistantClient) -> None:
    with pytest.raises(ToolError) as exc_info:
        await IntegrationTools(client).ha_set_integration(
            domain="nope", log_level="DEBUG"
        )

    error = json.loads(str(exc_info.value))["error"]
    assert error["code"] == "RESOURCE_NOT_FOUND"


@pytest.mark.unit
@pytest.mark.parametrize(
    ("persistence", "note"),
    [("permanent", "every Home Assistant restart"), ("none", "until the next")],
)
async def test_log_persistence_reaches_core(
    client: HomeAssistantClient, persistence: str, note: str
) -> None:
    with patch.object(
        client, "send_websocket_message", wraps=client.send_websocket_message
    ) as ws:
        result = await IntegrationTools(client).ha_set_integration(
            domain="zha", log_level="DEBUG", log_persistence=persistence
        )

    assert ws.await_args is not None
    sent = ws.await_args.args[0]
    assert sent["persistence"] == persistence
    assert note in result["note"]


@pytest.mark.unit
@pytest.mark.parametrize(
    "kwargs",
    [
        {"domain": "zha"},
        {"entry_id": "abc123", "enabled": True},
        {"entry_id": "abc123", "config": {"x": 1}},
    ],
)
async def test_log_persistence_needs_a_log_level(
    client: HomeAssistantClient, kwargs: dict[str, Any]
) -> None:
    with (
        patch.object(
            client, "send_websocket_message", wraps=client.send_websocket_message
        ) as ws,
        pytest.raises(ToolError) as exc_info,
    ):
        await IntegrationTools(client).ha_set_integration(
            log_persistence="permanent", **kwargs
        )

    error = json.loads(str(exc_info.value))["error"]
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "log_level" in error["message"]
    ws.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "level", "persistence"),
    [("persistence", "DEBUG", "forever"), ("level", "LOUD", "once")],
)
async def test_core_refusing_a_level_or_persistence_surfaces_its_error(
    client: HomeAssistantClient, field: str, level: str, persistence: str
) -> None:
    """Both go to Core as given: Core's logger validates them."""
    message = {
        "type": "logger/integration_log_level",
        "integration": "zha",
        "level": level,
        "persistence": persistence,
    }
    core_reply = await client.send_websocket_message(message)
    assert core_reply["success"] is False
    core_error = core_reply["error"]
    assert field in core_error

    with (
        patch.object(
            client, "send_websocket_message", wraps=client.send_websocket_message
        ) as ws,
        pytest.raises(ToolError) as exc_info,
    ):
        await IntegrationTools(client).ha_set_integration(
            domain="zha", log_level=level, log_persistence=persistence
        )

    error = json.loads(str(exc_info.value))["error"]
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert core_error in error["message"]
    assert ws.await_args is not None
    assert ws.await_args.args[0][field] == message[field]
