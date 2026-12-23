"""Routing tests for ``ha_get_overview`` over the ``ha_mcp_tools`` component.

With the component, ``ha_get_overview`` reads states, service names and the
entity and area registries in one ``ha_mcp_tools/overview`` WebSocket call,
Core's ``config__get_core_config`` and ``repairs__get_issues`` through
``ha_mcp_tools/llm_tool_call``, the ``statistics_issue`` beside Core's repairs from
``ha_mcp_tools/statistics_issues``, and ``ai_insights`` and ``home_summaries`` from
``ha_mcp_tools/overview_insights``; config and notifications come from Core itself
on either path. These tests pin that fast path, the error-taxonomy fallbacks
(silent on ``unknown_command``; legacy + ``warnings[]`` on a command timeout or a
dropped connection), the active-visibility routing (the filter is applied
server-side, so the component still serves), and parity between the two serving
paths over the same Core.

The tool runs on the server's own client against a real ``hass``; spies on the
client's reads let a test assert that on the component path only what Core or the
component answers for the requested keys is read, never states or services.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from custom_components.ha_mcp_tools import websocket_api as component_ws_api
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import (
    HomeAssistantWebSocketClient,
    websocket_manager,
)
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools
from ha_mcp.visibility import resolver
from ha_mcp.visibility.model import VisibilityConfig
from ha_mcp.visibility.persistence import save_visibility_config

from ._client_spies import sent_commands
from ._component_frames import drop_connection_on, held
from ._search_tool import _setup_visibility_disabled

_OVERVIEW = "ha_mcp_tools/overview"
_FELL_BACK = "served via legacy path"


@pytest.fixture(autouse=True)
def _quiet_tail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the wrapper's server-side tail: no settings sidecar or HTTP mount
    on the host can leak a ``settings_url`` into the assertions."""
    monkeypatch.setattr("ha_mcp.stdio_settings_sidecar.live_sidecar_url", lambda: None)
    monkeypatch.setattr("ha_mcp.settings_ui.get_http_settings_prefix", lambda: None)


@pytest.fixture
async def client(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """``core_client`` on a ``hass`` that answers every legacy overview read
    and, through ``llm``, Core's own repairs tool the component calls, with a
    light and a temperature sensor in a Kitchen area."""
    for domain in ("config", "persistent_notification", "repairs", "llm"):
        assert await async_setup_component(hass, domain, {})
    kitchen = ar.async_get(hass).async_create("Kitchen")
    registry = er.async_get(hass)
    for domain, object_id in (("light", "kitchen"), ("sensor", "kitchen_temp")):
        entry = registry.async_get_or_create(
            domain, "test", object_id, suggested_object_id=object_id
        )
        registry.async_update_entity(entry.entity_id, area_id=kitchen.id)
    hass.states.async_set("light.kitchen", "on", {"friendly_name": "Kitchen"})
    hass.states.async_set(
        "sensor.kitchen_temp",
        "21",
        {"friendly_name": "Kitchen Temp", "device_class": "temperature"},
    )
    return core_client


@pytest.fixture
def component(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """The same client with the component's commands registered."""
    return component_core_client


@pytest.fixture
async def socket(client: HomeAssistantClient) -> HomeAssistantWebSocketClient:
    return await websocket_manager.get_client(
        url=client.base_url, token=client.token, verify_ssl=False
    )


@pytest.fixture
def hidden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An active visibility filter denying ``light.kitchen``."""
    save_visibility_config(
        tmp_path,
        VisibilityConfig(
            enabled=True, exclude_categories=[], deny_entity_ids=["light.kitchen"]
        ),
    )
    monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)


@pytest.fixture
def unfiltered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _setup_visibility_disabled(tmp_path, monkeypatch)


def _tools(client: HomeAssistantClient) -> SearchTools:
    return SearchTools(client, SmartSearchTools(client=client))


@contextmanager
def _legacy_reads(client: HomeAssistantClient) -> Iterator[list[AsyncMock]]:
    """Spies on the overview's client reads; Core still answers each."""
    with (
        patch.object(client, "get_states", wraps=client.get_states) as states,
        patch.object(client, "get_services", wraps=client.get_services) as services,
        patch.object(client, "get_config", wraps=client.get_config) as config,
        patch.object(
            client, "send_websocket_message", wraps=client.send_websocket_message
        ) as bridge,
        patch.object(client, "run_ws_command", wraps=client.run_ws_command) as run,
    ):
        yield [states, services, config, bridge, run]


def _total(spies: list[AsyncMock]) -> int:
    return sum(spy.await_count for spy in spies)


def _only_core_owned_reads(spies: list[AsyncMock], *, hidden: bool = False) -> bool:
    """Beside the component's ``overview``, only Core's config and notifications
    are read, Core's own config and repairs tools through the component's
    ``llm_tool_call``, and the component's hidden set when a filter is active."""
    states, services, config, bridge, run = spies
    sent = sorted(
        call.args[0]["type"] for spy in (bridge, run) for call in spy.await_args_list
    )
    expected = [
        "persistent_notification/get",
        "ha_mcp_tools/llm_tool_call",
        "ha_mcp_tools/llm_tool_call",
    ]
    if hidden:
        expected.append("ha_mcp_tools/hidden_entities")
    return (
        states.await_count == services.await_count == 0
        and config.await_count == 1
        and sent == sorted(expected)
    )


def _overview_frames(spy: AsyncMock) -> int:
    return sum(1 for c in spy.call_args_list if c.args[0] == _OVERVIEW)


async def _overview(
    client: HomeAssistantClient, **kwargs: Any
) -> tuple[dict[str, Any], list[AsyncMock]]:
    with _legacy_reads(client) as spies:
        resp: dict[str, Any] = await _tools(client).ha_get_overview(
            detail_level="standard", **kwargs
        )
    assert resp["success"] is True
    return resp, spies


def _fell_back(resp: dict[str, Any], reason: str) -> bool:
    return any(reason in w and _FELL_BACK in w for w in resp.get("warnings", []))


@pytest.mark.usefixtures("unfiltered")
class TestRouting:
    async def test_component_fast_path_skips_legacy_fetches(
        self,
        hass: HomeAssistant,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
    ) -> None:
        """When the component serves overview, the entity data comes from it alone."""
        with sent_commands(socket) as sent:
            resp, spies = await _overview(client)

        assert resp["system_summary"]["total_entities"] == len(hass.states.async_all())
        assert resp["system_info"]["version"] == hass.config.as_dict()["version"]
        assert _only_core_owned_reads(spies)
        assert _overview_frames(sent) == 1

    @pytest.mark.parametrize(
        ("fields", "config_reads", "commands"),
        [
            (["system_summary"], 1, []),
            (["domain_stats", "notifications"], 0, ["persistent_notification/get"]),
            (["domain_stats", "repairs"], 0, ["ha_mcp_tools/llm_tool_call"]),
            (["domain_stats", "system_info"], 1, ["ha_mcp_tools/llm_tool_call"]),
            (["domain_stats", "ai_insights"], 0, ["ha_mcp_tools/overview_insights"]),
            (["domain_stats", "home_summaries"], 0, ["ha_mcp_tools/overview_insights"]),
        ],
    )
    async def test_a_projected_overview_reads_only_what_it_returns(
        self,
        hass: HomeAssistant,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
        fields: list[str],
        config_reads: int,
        commands: list[str],
    ) -> None:
        """Core's config is read for ``system_info`` or the summary's version;
        the notifications, the repairs, the URLs in use and the frontend's rules
        only for their own keys."""
        with _legacy_reads(client) as spies, sent_commands(socket) as sent:
            resp = await _tools(client).ha_get_overview(fields=fields)
        config = spies[2]

        assert resp["success"] is True
        assert config.await_count == config_reads
        assert [
            call.args[0]
            for call in sent.await_args_list
            if call.args[0] != "ha_mcp_tools/info"
        ] == [_OVERVIEW, *commands]

    async def test_caps_probed_once_across_overviews(
        self,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
    ) -> None:
        """The info probe is cached: two overviews, one ha_mcp_tools/info call."""
        with sent_commands(socket) as sent:
            await _overview(client)
            await _overview(client)

        assert [c.args[0] for c in sent.call_args_list].count("ha_mcp_tools/info") == 1

    async def test_without_the_component_uses_legacy(
        self, client: HomeAssistantClient, socket: HomeAssistantWebSocketClient
    ) -> None:
        """No component (``info`` is ``unknown_command``) → the legacy path, and
        the overview command is never attempted."""
        with sent_commands(socket) as sent:
            _, spies = await _overview(client)

        states = spies[0]
        states.assert_awaited_once()
        assert _overview_frames(sent) == 0


@pytest.mark.usefixtures("unfiltered")
class TestFallbacks:
    @pytest.mark.legacy_component_fallback
    async def test_unknown_command_falls_back_silently(
        self,
        hass: HomeAssistant,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A component downgraded since the probe no longer registers the
        command; Core answers ``unknown_command`` → legacy, no warning."""
        monkeypatch.delitem(hass.data["websocket_api"], _OVERVIEW)

        resp, (states, _, config, bridge, _) = await _overview(client)

        states.assert_awaited_once()
        config.assert_awaited_once()
        sent = [c.args[0]["type"] for c in bridge.await_args_list]
        assert sent.count("config/entity_registry/list") == 1
        # Core's own config and repairs tools still answer through the component.
        assert sent.count("ha_mcp_tools/llm_tool_call") == 2
        assert not any(_FELL_BACK in w for w in resp.get("warnings", []))

    @pytest.mark.legacy_component_fallback
    async def test_command_timeout_falls_back_with_warning(
        self,
        hass: HomeAssistant,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The component's overview answering too late → legacy + a warning.
        A command error other than ``unknown_command`` takes the same branch.
        The frontend's rules are left out: their first read builds the
        frontend's index, longer than the held block's wait."""
        async with held(hass, _OVERVIEW, monkeypatch, client=client):
            resp, (states, *_) = await _overview(
                client, fields=["domain_stats", "warnings"]
            )

        states.assert_awaited_once()
        assert _fell_back(resp, "component overview path failed")

    @pytest.mark.legacy_component_fallback
    async def test_connection_drop_falls_back_with_warning(
        self,
        hass: HomeAssistant,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
    ) -> None:
        """A dropped connection on the overview command → legacy + a warning,
        not a propagated error: the legacy overview reads REST states/services
        and the registry bridge, which reconnects."""
        drop_connection_on(hass, _OVERVIEW, socket)

        resp, (states, *_) = await _overview(client)

        states.assert_awaited_once()
        assert _fell_back(resp, "component overview connection error")


class TestVisibility:
    @pytest.mark.usefixtures("hidden")
    async def test_visibility_active_still_routes_through_component(
        self,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
    ) -> None:
        """Unlike ``ha_search``, the overview drops the hidden entities from the
        component's slices itself; the component names them, and the denied
        entity is excluded from the counts."""
        with sent_commands(socket) as sent:
            resp, spies = await _overview(client)

        assert _overview_frames(sent) == 1
        assert _only_core_owned_reads(spies, hidden=True)
        assert resp["system_summary"]["total_entities"] == 1
        assert "light" not in resp["domain_stats"]

    async def test_enabled_but_no_active_dimension_still_uses_component(
        self,
        client: HomeAssistantClient,
        component: HomeAssistantClient,
        socket: HomeAssistantWebSocketClient,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """enabled=True with every dimension cleared hides nothing → component."""
        save_visibility_config(
            tmp_path, VisibilityConfig(enabled=True, exclude_categories=[])
        )
        monkeypatch.setattr(resolver, "get_data_dir", lambda: tmp_path)

        with sent_commands(socket) as sent:
            _, spies = await _overview(client)

        assert _overview_frames(sent) == 1
        assert _only_core_owned_reads(spies, hidden=True)


@pytest.mark.parametrize(
    "visibility", ["unfiltered", "hidden"], ids=["no-filter", "filter-active"]
)
async def test_component_and_legacy_responses_match(
    hass: HomeAssistant,
    client: HomeAssistantClient,
    second_client: HomeAssistantClient,
    request: pytest.FixtureRequest,
    visibility: str,
) -> None:
    """The component path and the legacy path give the same overview of the
    same Core, with or without an active visibility filter: the component's
    entity rows carry the area Core resolves, the legacy path joins the device
    registry. Only the component adds the URLs Core's own config tool names and
    the frontend's rules; without it, a warning says each needs the component."""
    request.getfixturevalue(visibility)
    # Probed before the component is registered: this client stays legacy.
    legacy, legacy_reads = await _overview(client)
    assert _total(legacy_reads) > 0
    component_ws_api.async_register_commands(hass)

    component, spies = await _overview(second_client)

    assert _only_core_owned_reads(spies, hidden=visibility == "hidden")
    added = set(component["system_info"]) - set(legacy["system_info"])
    assert added == {"internal_url_in_use", "external_url_in_use"}
    for key in added:
        del component["system_info"][key]
    assert set(component) - set(legacy) == {"ai_insights", "home_summaries"}
    del component["ai_insights"], component["home_summaries"]
    hints = legacy.pop("warnings")
    assert len(hints) == 2
    assert all(COMPONENT_INSTALL_HINT in hint for hint in hints)
    assert component == legacy


@pytest.mark.usefixtures("unfiltered")
async def test_over_nested_domains_string_is_a_validation_error(
    client: HomeAssistantClient, component: HomeAssistantClient
) -> None:
    """``domains`` was the one list parameter parsed outside a ``ValueError``
    handler, so a string nested past the recursion limit escaped the tool as a
    bare exception and FastMCP reported generic tool text (Codex, PR #2375).
    It is refused as a structured validation error naming the parameter, and
    nothing is fetched."""
    with _legacy_reads(client) as spies, pytest.raises(ToolError) as exc:
        await _tools(client).ha_get_overview(domains="[" * 20_000)

    payload = json.loads(str(exc.value))
    assert payload["error"]["code"].startswith("VALIDATION")
    assert payload.get("parameter") == "domains" or "domains" in str(payload)
    assert _total(spies) == 0
