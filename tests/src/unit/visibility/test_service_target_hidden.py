"""The visibility hidden set a service target must leave out (#2632).

``load_service_target_hidden`` resolves the hidden entities strictly before
dispatch: the component route uses the component's hidden-entities answer, the
frozen no-component legacy route filters only in enforce mode, and a config
or resolution failure fails closed with ``ENTITY_VISIBILITY_ENFORCED`` without
naming any hidden entity.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.component_api import component_absent, get_component_caps
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.gate import load_service_target_hidden
from ha_mcp.visibility.model import VisibilityConfig

from .._switched_states import set_up_devices
from .._tool_errors import error_body, rejected_call_body
from ._visibility_core import error_code


@pytest.fixture(autouse=True)
async def registry_commands(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, "config", {})


async def test_inactive_filter_returns_nothing_without_loading(
    set_config: Callable[..., VisibilityConfig],
) -> None:
    set_config(enabled=False, enforce=True, deny_entity_ids=["light.hidden"])

    with patch.object(
        resolver, "load_hidden_set", AsyncMock(wraps=resolver.load_hidden_set)
    ) as load:
        hidden = await load_service_target_hidden(object())

    assert hidden == set()
    load.assert_not_awaited()


async def test_component_route_uses_the_component_hidden_set_strictly(
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_config(enabled=True, enforce=False, deny_entity_ids=["light.hidden"])
    original = resolver.load_hidden_set
    seen: list[dict[str, Any]] = []

    async def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return await original(*args, **kwargs)

    monkeypatch.setattr(resolver, "load_hidden_set", spy)

    hidden = await load_service_target_hidden(component_core_client)

    assert hidden == {"light.hidden"}
    assert seen == [{"strict": True}]


async def test_legacy_no_component_route_skips_the_filter_without_enforce(
    core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    set_config(enabled=True, enforce=False, deny_entity_ids=["light.hidden"])

    with (
        patch.object(
            resolver, "load_hidden_set", AsyncMock(wraps=resolver.load_hidden_set)
        ) as load,
        patch.object(core_client, "get_states", wraps=core_client.get_states) as states,
    ):
        hidden = await load_service_target_hidden(core_client, legacy_no_component=True)

    assert hidden == set()
    load.assert_not_awaited()
    states.assert_not_awaited()


async def test_legacy_no_component_route_filters_under_enforce(
    core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
) -> None:
    set_config(enabled=True, enforce=True, deny_entity_ids=["light.hidden"])
    assert await get_component_caps(core_client) is None
    assert component_absent(core_client)

    with patch.object(
        core_client, "get_states", wraps=core_client.get_states
    ) as states:
        hidden = await load_service_target_hidden(core_client, legacy_no_component=True)

    assert hidden == {"light.hidden"}
    states.assert_awaited_once()


async def test_a_config_load_failure_fails_closed(
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_config(enabled=True, enforce=True, deny_entity_ids=["light.hidden"])

    def broken(_data_dir: Any) -> VisibilityConfig:
        raise RuntimeError("bad visibility config")

    monkeypatch.setattr(resolver, "load_visibility_config", broken)

    with pytest.raises(ToolError) as exc:
        await load_service_target_hidden(component_core_client)

    body = error_body(exc)
    assert error_code(exc) == "ENTITY_VISIBILITY_ENFORCED"
    assert "could not be checked" in body["error"]["message"]
    assert "light.hidden" not in str(body)


async def test_a_strict_resolution_failure_fails_closed(
    component_core_client: HomeAssistantClient,
    set_config: Callable[..., VisibilityConfig],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_config(enabled=True, enforce=True, deny_entity_ids=["light.hidden"])

    async def degraded(*args: Any, **kwargs: Any) -> Any:
        raise resolver.VisibilityDataUnavailable("Assist exposure data unavailable")

    monkeypatch.setattr(resolver, "load_hidden_set", degraded)

    with pytest.raises(ToolError) as exc:
        await load_service_target_hidden(component_core_client)

    body = error_body(exc)
    assert error_code(exc) == "ENTITY_VISIBILITY_ENFORCED"
    assert "light.hidden" not in str(body)


class TestLegacyToolFiltering:
    @pytest.fixture(autouse=True)
    async def all_hidden(
        self, hass: HomeAssistant, set_config: Callable[..., VisibilityConfig]
    ) -> None:
        set_config(enabled=True, enforce=True, deny_entity_ids=["light.hidden"])
        await set_up_devices(hass, {"light.visible": "off"})

    async def test_a_fully_hidden_legacy_target_is_refused_without_naming_it(
        self, core_client: HomeAssistantClient
    ) -> None:
        tools = ServiceTools(core_client, DeviceControlTools(core_client))

        with patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as post:
            body = await rejected_call_body(
                tools.ha_call_service(
                    domain="light",
                    service="turn_on",
                    entity_id="light.hidden",
                    wait=False,
                )
            )

        assert body["parameter"] == "entity_id"
        assert "target matches no visible entities" in body["error"]["message"]
        assert "light.hidden" not in str(body)
        post.assert_not_awaited()

    async def test_a_partly_hidden_legacy_csv_drops_the_hidden_ids(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        calls: list[ServiceCall] = []

        async def _turn_on(call: ServiceCall) -> None:
            calls.append(call)

        hass.services.async_register("test", "turn_on", _turn_on)
        tools = ServiceTools(core_client, DeviceControlTools(core_client))

        with patch.object(
            core_client, "call_service", wraps=core_client.call_service
        ) as post:
            result = await tools.ha_call_service(
                domain="light",
                service="turn_on",
                entity_id="light.visible,light.hidden",
                wait=False,
            )

        assert result["success"] is True
        post.assert_awaited_once()
        sent = post.await_args
        assert sent is not None
        assert sent.args[2]["entity_id"] == "light.visible"
        warnings = result.get("warnings", [])
        assert any("hid 1 target entity" in item for item in warnings)
        assert not any("light.hidden" in item for item in warnings)
        assert calls == []
