"""``load_hidden_set`` on real Core without the component: the config file,
the registry, and Assist exposure, which only the component reads.

The registry and states each test hands the resolver are Core's own replies to
the server's client.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import save_visibility_config
from ha_mcp.visibility.resolver import load_hidden_set

_ASSIST_READS = {
    "homeassistant/expose_entity/list",
    "homeassistant/expose_new_entities/get",
}


@pytest.fixture(autouse=True)
async def assist_api(hass: HomeAssistant) -> None:
    """Load the integrations that answer the registry and Assist reads."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "config", {})


@pytest.fixture
def save_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Write a config file to the data dir the resolver reads."""
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)

    def _save(**kwargs: Any) -> None:
        kwargs.setdefault("exclude_categories", [])
        save_visibility_config(tmp_path, VisibilityConfig(enabled=True, **kwargs))

    return _save


def _register(
    entity_registry: er.EntityRegistry,
    entity_id: str,
    entity_category: EntityCategory | None = None,
) -> None:
    domain, _, object_id = entity_id.partition(".")
    entry = entity_registry.async_get_or_create(
        domain,
        "test",
        object_id,
        suggested_object_id=object_id,
        entity_category=entity_category,
    )
    assert entry.entity_id == entity_id


async def _registry(client: HomeAssistantClient) -> dict[str, Any]:
    reply = await client.send_websocket_message({"type": "config/entity_registry/list"})
    assert reply["success"] is True
    return reply


def _assist_reads(send: AsyncMock) -> list[str]:
    return [
        call.args[0]["type"]
        for call in send.await_args_list
        if call.args[0]["type"] in _ASSIST_READS
    ]


def _assist_degraded(warnings: list[str]) -> bool:
    return any("skips respect_assist_exposure" in w for w in warnings)


async def test_category_in_saved_config_hides_registry_entity(
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
    save_config: Any,
) -> None:
    """The saved config's category filter hides a diagnostic registry entity."""
    save_config(exclude_categories=["diagnostic"])
    _register(entity_registry, "sensor.diag", EntityCategory.DIAGNOSTIC)
    _register(entity_registry, "sensor.plain")

    hidden, warnings = await load_hidden_set(await _registry(core_client))

    assert hidden == {"sensor.diag"}
    assert warnings == []


async def test_corrupt_config_file_fails_open_with_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
) -> None:
    """A corrupt config hides nothing and says the filter is off."""
    (tmp_path / "entity_visibility.json").write_text("{ corrupt")
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)
    _register(entity_registry, "sensor.diag", EntityCategory.DIAGNOSTIC)

    hidden, warnings = await load_hidden_set(await _registry(core_client))

    assert hidden == set()
    assert any("could not be loaded" in w for w in warnings)


async def test_entity_allowlist_skips_the_assist_reads(
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
    save_config: Any,
) -> None:
    """An entity allowlist overrides Assist, so its data is never fetched."""
    save_config(
        exclude_categories=["diagnostic"],
        allow_entity_ids=["light.a"],
        respect_assist_exposure=True,
    )
    _register(entity_registry, "light.a", EntityCategory.DIAGNOSTIC)
    _register(entity_registry, "light.b")
    registry = await _registry(core_client)

    with patch.object(
        core_client,
        "send_websocket_message",
        AsyncMock(wraps=core_client.send_websocket_message),
    ) as send:
        hidden, warnings = await load_hidden_set(registry, None, core_client)

    assert hidden == {"light.b"}
    assert warnings == []
    send.assert_not_awaited()


async def test_assist_exposure_without_the_component_is_skipped(
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
    save_config: Any,
) -> None:
    """Without the component no Assist read is made: the dimension is skipped
    with a warning and the deny list still hides."""
    save_config(respect_assist_exposure=True, deny_entity_ids=["light.denied"])
    _register(entity_registry, "light.a")
    registry = await _registry(core_client)

    with patch.object(
        core_client,
        "send_websocket_message",
        AsyncMock(wraps=core_client.send_websocket_message),
    ) as send:
        hidden, warnings = await load_hidden_set(registry, None, core_client)

    assert hidden == {"light.denied"}
    assert _assist_degraded(warnings)
    assert _assist_reads(send) == []


async def test_assist_exposure_without_the_component_fails_closed_in_strict_mode(
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
    save_config: Any,
) -> None:
    """Enforcement refuses rather than skip the Assist dimension, with the
    component's own error."""
    save_config(respect_assist_exposure=True)
    _register(entity_registry, "light.a")
    registry = await _registry(core_client)

    with pytest.raises(ToolError, match="cannot apply respect_assist_exposure"):
        await load_hidden_set(registry, None, core_client, strict=True)


async def test_strict_entity_allowlist_does_not_need_assist(
    entity_registry: er.EntityRegistry,
    core_client: HomeAssistantClient,
    save_config: Any,
) -> None:
    """Under an entity allowlist, strict mode neither reads Assist nor refuses
    when Assist would be unanswered."""
    save_config(allow_entity_ids=["light.a"], respect_assist_exposure=True)
    _register(entity_registry, "light.a")
    _register(entity_registry, "light.b")
    registry = await _registry(core_client)

    with patch.object(
        core_client,
        "send_websocket_message",
        side_effect=HomeAssistantConnectionError("ws down"),
    ) as send:
        hidden, warnings = await load_hidden_set(
            registry, None, core_client, strict=True
        )

    assert hidden == {"light.b"}
    assert warnings == []
    send.assert_not_awaited()
