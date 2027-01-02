"""``ha_get_overview``: system_info, ``fields=`` projection and server metadata.

The tool runs over the server's own client against a real ``hass``; every
config, notification and repairs answer comes from Core.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.auth.models import User
from homeassistant.components import persistent_notification
from homeassistant.components.config.llm import GetCoreConfigTool
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component

from ha_mcp import settings_ui, update_check
from ha_mcp._vendor.fastmcp import Client, FastMCP
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.mcp.types import Implementation
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.config import reset_global_settings
from ha_mcp.tool_catalog import CatalogMode, catalog_endpoint
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools, register_search_tools

from ._client_spies import sent_messages
from ._overview_search import _no_sidecar
from ._overview_search import smart as smart
from ._overview_search import tools as tools
from ._real_server import build_server
from ._repairs_tool_core import cores_tool
from ._tool_errors import rejected_call_body
from ._update_check_sources import PyPI
from ._update_check_sources import pypi as pypi


@pytest.fixture
async def answering(hass: HomeAssistant, core_client: HomeAssistantClient) -> None:
    """Load the integrations that answer the registry, notification and
    repairs reads of the overview."""
    for domain in ("config", "persistent_notification", "repairs"):
        assert await async_setup_component(hass, domain, {})


@pytest.fixture
async def answering_llm(answering: None, hass: HomeAssistant) -> None:
    """``answering`` plus ``llm``, which serves Core's own tools to the
    component's ``llm_tool_call``."""
    assert await async_setup_component(hass, "llm", {})


@pytest.fixture
def component_tools(component_core_client: HomeAssistantClient) -> SearchTools:
    client = component_core_client
    return SearchTools(client, SmartSearchTools(client=client))


@pytest.fixture
def core_config_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """Core's own ``config__get_core_config`` raises."""
    monkeypatch.setattr(
        GetCoreConfigTool,
        "async_call",
        AsyncMock(side_effect=HomeAssistantError("config unreadable")),
    )


@pytest.mark.parametrize(
    "fields", [None, ["system_info"]], ids=["whole-overview", "system-info-only"]
)
async def test_with_the_component_system_info_has_the_urls_core_uses(
    hass: HomeAssistant,
    hass_admin_user: User,
    component_core_client: HomeAssistantClient,
    component_tools: SearchTools,
    answering_llm: None,
    fields: list[str] | None,
) -> None:
    """Beside Core's config, the component adds what Core's own
    ``config__get_core_config`` answers and ``/api/config`` lacks: the
    internal and external URL Home Assistant uses. ``base_url`` stays the
    server's own address."""
    await hass.config.async_update(internal_url="http://192.0.2.10:8123")

    info = (await component_tools.ha_get_overview(fields=fields))["system_info"]

    core = (await cores_tool(hass, hass_admin_user, "config__get_core_config", {}))[
        "result"
    ]
    assert info["internal_url_in_use"] == core["internal_url_in_use"]
    assert info["internal_url_in_use"] == "http://192.0.2.10:8123"
    assert info["external_url_in_use"] == core["external_url_in_use"]
    assert info["base_url"] == component_core_client.base_url


async def test_a_raise_of_cores_config_tool_warns_and_keeps_system_info(
    component_tools: SearchTools, answering_llm: None, core_config_raises: None
) -> None:
    """What Core's ``config__get_core_config`` raised is a warning; the config
    from ``/api/config`` is still served."""
    result = await component_tools.ha_get_overview(fields=["system_info"])

    assert result["system_info"]["version"] == __version__
    assert "internal_url_in_use" not in result["system_info"]
    assert any("config unreadable" in w for w in result["warnings"])


async def test_cores_config_raise_is_warned_when_the_config_read_fails_too(
    component_core_client: HomeAssistantClient,
    component_tools: SearchTools,
    answering_llm: None,
    core_config_raises: None,
) -> None:
    """Core's own raise is still a warning when ``/api/config`` gets no answer."""
    with patch.object(
        component_core_client,
        "get_config",
        side_effect=HomeAssistantConnectionError("config unavailable"),
    ):
        result = await component_tools.ha_get_overview(fields=["system_info"])

    assert "system_info" not in result
    assert any("config unreadable" in w for w in result["warnings"])
    assert any("config unavailable" in w for w in result["warnings"])


async def test_without_the_component_system_info_is_cores_config_alone(
    tools: SearchTools, answering: None
) -> None:
    """Without the component nothing is added to Core's ``/api/config``."""
    info = (await tools.ha_get_overview(fields=["system_info"]))["system_info"]

    assert "internal_url_in_use" not in info
    assert "external_url_in_use" not in info


@pytest.fixture
def full_collection(smart: SmartSearchTools) -> Iterator[AsyncMock]:
    """A spy on the entity-wide collection; it still runs."""
    with patch.object(
        smart, "get_system_overview", wraps=smart.get_system_overview
    ) as spy:
        yield spy


@pytest.fixture
def sent(core_client: HomeAssistantClient) -> Iterator[AsyncMock]:
    """A spy on every WebSocket command ``core_client`` sends; Core still
    answers each."""
    with sent_messages(core_client) as spy:
        yield spy


@pytest.fixture
def config_read(core_client: HomeAssistantClient) -> Iterator[AsyncMock]:
    """A spy on the config read; Core still answers it."""
    with patch.object(core_client, "get_config", wraps=core_client.get_config) as spy:
        yield spy


@pytest.fixture
def config_unanswered(core_client: HomeAssistantClient) -> Iterator[None]:
    """The config read gets no answer at all."""
    with patch.object(
        core_client,
        "get_config",
        side_effect=HomeAssistantConnectionError("config unavailable"),
    ):
        yield


def _http_mounted(monkeypatch: pytest.MonkeyPatch, prefix: str | None) -> None:
    _no_sidecar(monkeypatch)
    monkeypatch.setattr("ha_mcp.settings_ui.get_http_settings_prefix", lambda: prefix)


# system_info


async def test_system_info_is_cores_config_with_the_components_counted(
    core_client: HomeAssistantClient, tools: SearchTools
) -> None:
    """Core's ``get_config`` passes through at every level; only ``full``
    lists the loaded components, every level counts them."""
    config = await core_client.get_config()
    components = config.pop("components")

    brief = (await tools.ha_get_overview(fields=["system_info"]))["system_info"]
    full = (await tools.ha_get_overview(detail_level="full", fields=["system_info"]))[
        "system_info"
    ]

    assert brief.items() >= config.items()
    assert "components" not in brief
    assert brief["components_loaded"] == full["components_loaded"] == len(components)
    assert sorted(full["components"]) == sorted(components)


# fields= projection


@pytest.mark.parametrize("mode", ["full", "search"])
async def test_tool_discovery_hint_follows_the_connection_catalog(
    tools: SearchTools, answering: None, mode: CatalogMode
) -> None:
    """Only a search connection is told to discover tools with
    ha_search_tools; a full-catalog connection has no such tool."""
    with catalog_endpoint(mode):
        result = await tools.ha_get_overview()
    assert ("tool_discovery" in result) is (mode == "search")


async def test_unprojected_overview_returns_every_section(
    tools: SearchTools, answering: None
) -> None:
    result = await tools.ha_get_overview()

    assert result["success"] is True
    assert "system_info" in result
    assert "domain_stats" in result


async def test_single_field_projection_drops_every_other_section(
    tools: SearchTools, answering: None
) -> None:
    result = await tools.ha_get_overview(fields=["system_info"])

    assert result["success"] is True
    assert result["system_info"]["version"] == __version__
    for key in (
        "domain_stats",
        "area_analysis",
        "domains",
        "entity_summary",
        "total_entities",
        "repair_count",
    ):
        assert key not in result, f"unexpected key {key!r} survived projection"


async def test_system_info_projection_reads_only_the_config(
    tools: SearchTools,
    answering: None,
    config_read: AsyncMock,
    sent: AsyncMock,
    full_collection: AsyncMock,
) -> None:
    """A narrow response must also produce a narrow Home Assistant workload."""
    result = await tools.ha_get_overview(fields=["system_info"])

    assert result["system_info"]["version"] == __version__
    config_read.assert_awaited_once()
    assert [call.args[0]["type"] for call in sent.await_args_list] == ["get_config"]
    full_collection.assert_not_awaited()


async def test_independent_sections_read_only_their_own_commands(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: SearchTools,
    answering: None,
    config_read: AsyncMock,
    sent: AsyncMock,
    full_collection: AsyncMock,
) -> None:
    persistent_notification.async_create(
        hass, "Body", title="Test", notification_id="test"
    )

    result = await tools.ha_get_overview(
        fields=["system_info", "notifications", "notification_count", "repair_count"]
    )

    assert result["notification_count"] == 1
    assert result["repair_count"] == 0
    assert "system_info" in result
    config_read.assert_awaited_once()
    assert sorted(call.args[0]["type"] for call in sent.await_args_list) == [
        "get_config",
        "persistent_notification/get",
        "repairs/list_issues",
    ]
    full_collection.assert_not_awaited()
    assert result["notifications"] == await core_client.run_ws_command(
        {"type": "persistent_notification/get"}
    )


async def test_entity_field_projection_runs_the_full_collection(
    hass: HomeAssistant,
    tools: SearchTools,
    answering: None,
    full_collection: AsyncMock,
) -> None:
    for name in ("one", "two", "three"):
        hass.states.async_set(f"light.{name}", "on")

    result = await tools.ha_get_overview(fields=["domain_stats"])

    assert result["domain_stats"]["light"]["count"] == 3
    full_collection.assert_awaited_once()


async def test_mixed_projection_keeps_only_the_requested_sections(
    hass: HomeAssistant, tools: SearchTools, answering: None
) -> None:
    hass.states.async_set("light.one", "on")

    result = await tools.ha_get_overview(fields=["system_info", "domain_stats"])

    assert "system_info" in result
    assert result["domain_stats"]["light"]["count"] == 1
    assert "area_analysis" not in result


@pytest.mark.parametrize(
    ("fields", "named"), [(["domains"], "'domains'"), ([], "fields []")]
)
async def test_fields_that_name_no_key_are_answered_with_the_replys_own_keys(
    tools: SearchTools, answering: None, fields: list[str], named: str
) -> None:
    """``domains`` is a parameter, not a key of the reply."""
    full = await tools.ha_get_overview()

    result = await tools.ha_get_overview(fields=fields)

    assert result["success"] is True
    assert "domain_stats" not in result
    [warning] = [w for w in result["warnings"] if named in w]
    for name in full.keys() - {"success", "warnings"}:
        assert f"'{name}'" in warning


async def test_disabled_notifications_are_not_read(
    tools: SearchTools, sent: AsyncMock, full_collection: AsyncMock
) -> None:
    result = await tools.ha_get_overview(
        fields=["notifications"], include_notifications=False
    )

    assert result["success"] is True
    assert "notifications" not in result
    assert result["warnings"] == [
        "notifications ignored: include_notifications is false"
    ]
    sent.assert_not_awaited()
    full_collection.assert_not_awaited()


async def test_warnings_projection_runs_the_full_collection(
    tools: SearchTools, answering: None, full_collection: AsyncMock
) -> None:
    """A caller asking only for ``warnings`` gets the entity collection's
    warnings, not only the narrow sections'."""
    await tools.ha_get_overview(fields=["warnings"])

    full_collection.assert_awaited_once()


async def test_unanswered_config_read_degrades_system_info_with_warning(
    tools: SearchTools, config_unanswered: None, full_collection: AsyncMock
) -> None:
    result = await tools.ha_get_overview(fields=["system_info"])

    assert result["success"] is True
    assert "system_info" not in result
    url_hint, config_warning = result["warnings"]
    assert COMPONENT_INSTALL_HINT in url_hint
    assert "system_info" in config_warning and "config unavailable" in config_warning
    full_collection.assert_not_awaited()


async def test_repairs_still_read_after_system_info_failure(
    tools: SearchTools,
    answering: None,
    config_unanswered: None,
    sent: AsyncMock,
    full_collection: AsyncMock,
) -> None:
    result = await tools.ha_get_overview(fields=["system_info", "repair_count"])

    assert result["success"] is True
    assert result["repair_count"] == 0
    url_hint, config_warning = result["warnings"]
    assert COMPONENT_INSTALL_HINT in url_hint
    assert "system_info" in config_warning and "config unavailable" in config_warning
    sent.assert_awaited_once_with({"type": "repairs/list_issues"})
    full_collection.assert_not_awaited()


async def test_rejected_notifications_read_warns_instead_of_reporting_none(
    tools: SearchTools, full_collection: AsyncMock
) -> None:
    """Without the persistent_notification integration Core rejects the
    read; the overview says so rather than reporting no notifications."""
    result = await tools.ha_get_overview(fields=["notifications"])

    assert result["success"] is True
    assert "notifications" not in result
    [warning] = result["warnings"]
    assert "notifications" in warning
    assert "Unknown command" in warning
    assert "unknown_command" in warning
    full_collection.assert_not_awaited()


async def test_rejected_repairs_read_is_returned_by_repairs_error_projection(
    hass: HomeAssistant, tools: SearchTools, full_collection: AsyncMock
) -> None:
    assert await async_setup_component(hass, "config", {})

    result = await tools.ha_get_overview(fields=["repairs_error"])

    assert result["success"] is True
    assert result["repairs_error"].startswith("Could not fetch repairs: ")
    assert "Unknown command" in result["repairs_error"]
    assert result["repairs_error"].endswith("(Core code: unknown_command)")
    assert "warnings" not in result
    full_collection.assert_not_awaited()


async def test_rejected_repairs_read_survives_a_repair_count_projection(
    hass: HomeAssistant, tools: SearchTools, full_collection: AsyncMock
) -> None:
    """``repair_count`` alone would read 0, "none pending"; the error says the
    read never ran."""
    assert await async_setup_component(hass, "config", {})

    result = await tools.ha_get_overview(fields=["repair_count"])

    assert result["repair_count"] == 0
    assert result["repairs_error"].endswith("(Core code: unknown_command)")


async def test_non_list_fields_is_rejected_as_validation_failure(
    tools: SearchTools,
) -> None:
    fields: Any = 123

    with pytest.raises(ToolError) as exc_info:
        await tools.ha_get_overview(fields=fields)

    error = json.loads(str(exc_info.value))
    assert error["error"]["code"] == "VALIDATION_FAILED"
    assert error.get("parameter") == "fields"


# system_summary version


async def test_system_summary_carries_the_running_version(
    tools: SearchTools, answering: None
) -> None:
    result = await tools.ha_get_overview()

    assert result["system_summary"]["version"] == __version__


async def test_system_summary_version_unknown_when_config_unanswered(
    tools: SearchTools, answering: None, config_unanswered: None
) -> None:
    result = await tools.ha_get_overview()

    assert result["system_summary"]["version"] == "unknown"


# settings page (issues #863, #1458)


async def test_settings_url_hint_when_http_mounted(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Standalone HTTP cannot know its external host, so it points at the
    mount path instead of guessing a URL."""
    _http_mounted(monkeypatch, "/mcp")

    result = await tools.ha_get_overview()

    assert "settings_url" not in result
    assert "/mcp/settings" in result.get("settings_url_hint", "")


async def test_no_settings_fields_without_sidecar_or_http_mount(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    _http_mounted(monkeypatch, None)

    result = await tools.ha_get_overview()

    assert "settings_url" not in result
    assert "settings_url_hint" not in result


@pytest.mark.parametrize("rejected_secret", ["", "/private_{token}"])
async def test_rejected_registration_clears_stale_http_hint(
    tools: SearchTools,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    rejected_secret: str,
) -> None:
    """A rejected later registration must not advertise an older server."""
    monkeypatch.delenv("HA_MCP_EMBEDDED", raising=False)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    _no_sidecar(monkeypatch)
    server = build_server(monkeypatch, core_client)
    settings_ui.reset_http_settings_state()
    try:
        settings_ui.register_settings_routes(FastMCP("old"), server, secret_path="/old")
        assert settings_ui.get_http_settings_prefix() == "/old"
        settings_ui.register_settings_routes(
            FastMCP("new"), server, secret_path=rejected_secret
        )

        result = await tools.ha_get_overview()

        assert "settings_url_hint" not in result
    finally:
        settings_ui.reset_http_settings_state()


async def test_settings_url_hint_normalizes_trailing_slash(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``MCP_SECRET_PATH`` is not normalized, so ``/mcp/`` must not yield
    ``//settings``."""
    _http_mounted(monkeypatch, "/mcp/")

    result = await tools.ha_get_overview()

    hint = result.get("settings_url_hint", "")
    assert "/mcp/settings" in hint
    assert "/mcp//settings" not in hint


async def test_settings_url_hint_survives_fields_projection(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    _http_mounted(monkeypatch, "/mcp")

    result = await tools.ha_get_overview(fields=["system_info"])

    assert "system_info" in result
    assert "/mcp/settings" in result.get("settings_url_hint", "")


# Read Only Mode (#1569)


async def test_read_only_keys_absent_when_flag_off(tools: SearchTools) -> None:
    """Strict ``not in``, so emitting them on every overview is caught."""
    result = await tools.ha_get_overview()

    assert "read_only_mode" not in result
    assert "read_only_mode_hint" not in result


async def test_read_only_keys_present_and_survive_fields_projection(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A minimized overview still tells the agent writes are blocked."""
    monkeypatch.setenv("READ_ONLY_MODE", "true")
    reset_global_settings()

    result = await tools.ha_get_overview(fields=["system_info"])

    assert "system_info" in result
    assert result.get("read_only_mode") is True
    assert "Read Only Mode is ON" in result.get("read_only_mode_hint", "")


# the server's own update status and the calling client


async def test_ha_mcp_update_present_and_survives_projection(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch, pypi: PyPI
) -> None:
    monkeypatch.delenv(update_check.DISABLE_ENV, raising=False)
    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    monkeypatch.setattr(update_check, "get_version", lambda: "7.8.0")
    pypi.publish("ha-mcp", "7.9.0")

    result = await tools.ha_get_overview(fields=["system_info"])

    assert "system_info" in result
    notice = result["ha_mcp_update"]
    assert (notice["current"], notice["latest"], notice["update_available"]) == (
        "7.8.0",
        "7.9.0",
        True,
    )
    assert pypi.asked == ["ha-mcp"]


async def test_ha_mcp_update_absent_when_check_opted_out(tools: SearchTools) -> None:
    """With ``HA_MCP_DISABLE_UPDATE_CHECK`` set (as every unit test runs) the
    key is omitted entirely, not emitted as null."""
    result = await tools.ha_get_overview()

    assert "ha_mcp_update" not in result


async def test_mcp_client_reports_the_calling_client_through_projection(
    core_client: HomeAssistantClient,
) -> None:
    """Diagnosing a client needs no extra call: even a narrow overview names
    the client and the capabilities it declared."""
    mcp = FastMCP("overview")
    register_search_tools(
        mcp, core_client, smart_tools=SmartSearchTools(client=core_client)
    )

    async def elicit(*_args: Any) -> None:
        return None

    async with Client(
        mcp,
        client_info=Implementation(name="openai-mcp", version="1.0.0"),
        elicitation_handler=elicit,
    ) as client:
        call = await client.call_tool("ha_get_overview", {"fields": ["system_info"]})

    reported = call.structured_content["mcp_client"]
    assert reported["client_info"] == {
        "name": "openai-mcp",
        "version": "1.0.0",
        "title": "",
    }
    assert "elicitation.form" in reported["capabilities"]
    assert reported["protocol_version"] != "unknown"


# keys the fields= docstring promises


async def test_notifications_emitted_as_empty_list_when_none(
    tools: SearchTools, answering: None
) -> None:
    result = await tools.ha_get_overview()

    assert result["notifications"] == []
    assert result["notification_count"] == 0


async def test_fields_projection_returns_empty_lists_without_warning(
    tools: SearchTools, answering: None
) -> None:
    """On a clean instance both keys are present, so the projection's
    unknown-field warning stays silent."""
    result = await tools.ha_get_overview(fields=["notifications", "repairs"])

    assert result["notifications"] == []
    assert result["repairs"] == []
    joined = " ".join(str(w) for w in result.get("warnings") or [])
    assert "notifications" not in joined
    assert "repairs" not in joined


# Core keeps the refused socket's heartbeat timer until it is due.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_rejected_token_fails_the_whole_overview_with_its_code(
    core_client: HomeAssistantClient,
) -> None:
    client = HomeAssistantClient(core_client.base_url, "not-a-token")
    overview = SearchTools(client, SmartSearchTools(client=client)).ha_get_overview
    try:
        body = await rejected_call_body(overview())
    finally:
        await client.close()

    assert body["error"]["code"] == "AUTH_INVALID_TOKEN"


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_rejected_token_is_the_error_and_is_not_sent_again(
    answering: None, component_core_client: HomeAssistantClient
) -> None:
    """Every refused login counts toward Core's IP ban."""
    client = HomeAssistantClient(component_core_client.base_url, "not-a-token")
    try:
        tools = SearchTools(client, SmartSearchTools(client=client))
        with patch.object(client, "get_config", wraps=client.get_config) as read_again:
            body = await rejected_call_body(
                tools.ha_get_overview(fields=["system_info"])
            )
    finally:
        await client.close()

    assert body["error"]["code"] == "AUTH_INVALID_TOKEN"
    read_again.assert_not_called()
