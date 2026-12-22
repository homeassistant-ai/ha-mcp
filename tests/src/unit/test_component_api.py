"""The ``ha_mcp_tools`` capability gate (``component_api``) on real Home Assistant Core.

The server's own client probes ``ha_mcp_tools/info`` on a real ``hass``: the
component's commands answer it (``component_core_client``), or no component is
installed (``core_client``) and Core answers ``unknown_command``. Another
component version is the component's own constants changed; a Core restart is
the pooled WebSocket connection closing or being replaced.
"""

from __future__ import annotations

import logging
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch

import pytest
from freezegun.api import TickingDateTimeFactory
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
)
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.core_config import Config
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import CLIENT_ID, MockConfigEntry, MockUser

from custom_components.ha_mcp_tools import websocket_api as component_commands
from custom_components.ha_mcp_tools import yaml_rt
from custom_components.ha_mcp_tools.const import COMPONENT_VERSION
from custom_components.ha_mcp_tools.websocket_api.constants import (
    LIMITS,
    SCHEMA_VERSION,
)
from ha_mcp.__main__ import OAuthProxyClient
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.server.auth import AccessToken
from ha_mcp._vendor.mcp.server.auth.middleware.auth_context import auth_context_var
from ha_mcp._vendor.mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from ha_mcp._vendor.websockets.exceptions import ConnectionClosedError
from ha_mcp.client.rest_client import (
    HomeAssistantAuthError,
    HomeAssistantClient,
    HomeAssistantCommandError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ha_mcp.client.websocket_client import websocket_manager
from ha_mcp.tools import component_api
from ha_mcp.tools.component_api import (
    SUPPORTED_SCHEMA_VERSION,
    ComponentCaps,
    ComponentDiscoveryError,
    ask_component,
    component_probe_auth_kind,
    component_supports,
    get_component_caps,
    invalidate_caps,
)
from ha_mcp.tools.core_contract import include_core_contract
from ha_mcp.tools.helpers import tool_error_code
from ha_mcp.tools.tools_entities import EntityTools

from ._client_spies import sent_commands
from ._command_faults import dropped_on, pooled_socket, received, remove_commands
from ._component_frames import BOTH_SETTINGS, older_component
from ._server_entry import add_server_entry, set_up
from ._tool_errors import rejected_call_body

# A refused or malformed handshake is cached for 30 seconds, and so is a
# component found absent.
FAILURE_WINDOW_S = 30
ABSENCE_WINDOW_S = 30
# A capability the running component gains when it is upgraded.
UPGRADED = "added_by_the_upgrade"
# Core's freezer also freezes the event loop's clock; a ticking one keeps
# the client's WebSocket handshake polling.
TICKING = pytest.mark.freeze_time(tick=True)


def _at(freezer: TickingDateTimeFactory, mark: datetime, seconds: float) -> None:
    """Move the clock to ``seconds`` after ``mark``, a reading taken right after
    the probe that opened the window, so setup time never counts against it."""
    freezer.move_to(mark + timedelta(seconds=seconds))


def _info_probes(spy: AsyncMock) -> int:
    return sum(1 for call in spy.call_args_list if call.args[0] == "ha_mcp_tools/info")


async def _restart_core(client: HomeAssistantClient) -> None:
    """Core restarted: the pooled connection closed and the pool opened another."""
    await websocket_manager.disconnect()
    await pooled_socket(client)


async def _installed(hass: HomeAssistant, **entry: Any) -> None:
    """Core holds the component's config entry and has not finished starting."""
    assert await async_setup_component(hass, "config", {})
    MockConfigEntry(domain="ha_mcp_tools", **entry).add_to_hass(hass)
    hass.set_state(CoreState.starting)


async def test_the_component_info_is_what_routing_may_use(
    component_core_client: HomeAssistantClient,
) -> None:
    """Routing goes through exactly the commands the running component lists."""
    caps = await get_component_caps(component_core_client)

    assert caps is not None
    assert caps.capabilities == frozenset(component_commands.CAPABILITIES)
    assert caps.schema_version == SCHEMA_VERSION == SUPPORTED_SCHEMA_VERSION
    assert caps.component_version == COMPONENT_VERSION
    assert caps.limits == LIMITS
    assert all(
        component_supports(caps, name) for name in component_commands.CAPABILITIES
    )
    with pytest.raises(ToolError) as refused:
        component_supports(caps, UPGRADED)
    assert tool_error_code(refused.value) == "INTERNAL_ERROR"


async def test_a_client_without_tls_verification_probes_on_its_own_connection(
    component_core_client: HomeAssistantClient,
) -> None:
    """A ``verify_ssl=False`` client that probed over a verifying connection
    could never reach the component on an HTTPS install with its own
    certificate."""
    assert component_core_client.verify_ssl is False

    assert await get_component_caps(component_core_client) is not None

    assert (
        websocket_manager.pooled_client(
            url=component_core_client.base_url,
            token=component_core_client.token,
            verify_ssl=False,
        )
        is not None
    )


async def test_one_info_probe_serves_every_later_call(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    with received(hass, "ha_mcp_tools/info") as seen:
        first = await get_component_caps(component_core_client)
        second = await get_component_caps(component_core_client)

    assert first is second
    assert len(seen["ha_mcp_tools/info"]) == 1


@TICKING
async def test_an_absent_component_is_not_asked_again_within_its_window(
    core_client: HomeAssistantClient, freezer: TickingDateTimeFactory
) -> None:
    """Strict callers fall back to Core's own commands meanwhile."""
    socket = await pooled_socket(core_client)

    with sent_commands(socket) as sent:
        assert await get_component_caps(core_client) is None
        probed = datetime.now(UTC)
        _at(freezer, probed, ABSENCE_WINDOW_S - 1)
        assert await get_component_caps(core_client, strict=True) is None

    assert _info_probes(sent) == 1


@TICKING
async def test_a_component_set_up_after_the_probe_is_adopted_after_its_window(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    freezer: TickingDateTimeFactory,
) -> None:
    """Enabling a disabled entry sets the component up, registering its
    commands, with no restart."""
    assert await get_component_caps(core_client) is None
    probed = datetime.now(UTC)
    component_commands.async_register_commands(hass)
    _at(freezer, probed, ABSENCE_WINDOW_S + 1)

    assert isinstance(await get_component_caps(core_client), ComponentCaps)


async def test_a_component_of_another_schema_version_is_refused_and_logged_once(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unknown schema does not establish that any capability is missing."""
    monkeypatch.setattr(
        component_commands, "SCHEMA_VERSION", SUPPORTED_SCHEMA_VERSION + 1
    )

    with caplog.at_level(logging.WARNING, logger=component_api.__name__):
        first = await rejected_call_body(get_component_caps(component_core_client))
        second = await rejected_call_body(get_component_caps(component_core_client))

    assert first == second
    assert first["error"]["code"] == "INTERNAL_ERROR"
    assert "Update" not in str(first)
    warnings = [
        r.getMessage() for r in caplog.records if "schema_version" in r.getMessage()
    ]
    assert len(warnings) == 1
    assert str(SUPPORTED_SCHEMA_VERSION + 1) in warnings[0]
    assert str(SUPPORTED_SCHEMA_VERSION) in warnings[0]


async def test_a_lost_connection_is_not_cached_as_absence(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The first call after the connection recovers should see the component."""
    socket = await pooled_socket(component_core_client)
    with dropped_on(hass, "ha_mcp_tools/info", socket):
        body = await rejected_call_body(get_component_caps(component_core_client))
    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert isinstance(await get_component_caps(component_core_client), ComponentCaps)


async def test_invalidated_caps_are_probed_again(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await get_component_caps(component_core_client)

    with received(hass, "ha_mcp_tools/info") as seen:
        invalidate_caps(component_core_client)
        await get_component_caps(component_core_client)

    assert len(seen["ha_mcp_tools/info"]) == 1


@TICKING
async def test_working_caps_outlive_every_negative_window(
    component_core_client: HomeAssistantClient, freezer: TickingDateTimeFactory
) -> None:
    first = await get_component_caps(component_core_client)
    _at(freezer, datetime.now(UTC), ABSENCE_WINDOW_S * 10)

    assert isinstance(first, ComponentCaps)
    assert await get_component_caps(component_core_client) is first


async def test_a_component_upgraded_across_a_core_restart_is_adopted(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server outlives the restart that loaded the new component, and must
    not keep routing on the old one's caps (#2967)."""
    first = await get_component_caps(component_core_client)
    monkeypatch.setattr(
        component_commands, "CAPABILITIES", [*component_commands.CAPABILITIES, UPGRADED]
    )
    await _restart_core(component_core_client)

    with received(hass, "ha_mcp_tools/info") as seen:
        second = await get_component_caps(component_core_client)
        third = await get_component_caps(component_core_client)

    assert first is not None
    assert UPGRADED not in first.capabilities
    assert component_supports(second, UPGRADED)
    assert third is second
    assert len(seen["ha_mcp_tools/info"]) == 1


async def test_a_restart_after_installation_ends_the_cached_absence(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """An absence on the old connection must not hide the new entry for 5 min."""
    assert await get_component_caps(core_client) is None
    await _installed(hass)
    await _restart_core(core_client)

    body = await rejected_call_body(get_component_caps(core_client))
    assert body["error"]["code"] == "COMPONENT_STARTING"

    component_commands.async_register_commands(hass)
    assert await get_component_caps(core_client) is not None


async def test_caps_are_probed_again_once_their_connection_closed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core restarting closed the connection and the pool has not replaced it
    yet: caps from the component that went away are not trusted."""
    await get_component_caps(component_core_client)
    await (await pooled_socket(component_core_client)).disconnect()

    with received(hass, "ha_mcp_tools/info") as seen:
        await get_component_caps(component_core_client)

    assert len(seen["ha_mcp_tools/info"]) == 1


async def test_a_failed_reprobe_does_not_reuse_caps_across_a_restart(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await get_component_caps(component_core_client)
    await _restart_core(component_core_client)
    with (
        dropped_on(
            hass, "ha_mcp_tools/info", await pooled_socket(component_core_client)
        ),
        pytest.raises(ComponentDiscoveryError),
    ):
        await get_component_caps(component_core_client, strict=True)
    await websocket_manager.disconnect()
    monkeypatch.setattr(
        component_commands, "CAPABILITIES", [*component_commands.CAPABILITIES, UPGRADED]
    )

    after = await get_component_caps(component_core_client, strict=True)

    assert component_supports(after, UPGRADED)


@pytest.mark.usefixtures("core_registries")
async def test_the_listing_lacks_only_the_names_while_the_component_starts(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A live config entry is not an absent integration, even on a strict read."""
    await _installed(hass)
    async_expose_entity(hass, "conversation", "light.lamp", True)
    remove_commands(hass, "ha_mcp_tools/info")
    await _restart_core(component_core_client)
    tools = EntityTools(component_core_client)
    during = await rejected_call_body(
        get_component_caps(component_core_client, strict=True)
    )

    assert during["error"]["code"] == "COMPONENT_STARTING"
    assert "60 seconds" in during["error"]["suggestion"]
    assert not re.search(r"\b(update|reload|restart)\b", str(during), re.I)
    partial = await tools.ha_get_entity()
    assert partial["success"] and partial["partial"]
    assert "settings" in partial
    assert partial["exposed_entities"] == {"light.lamp": {"conversation": True}}
    assert "entity_info" not in partial
    (warning,) = partial["warnings"]
    assert "entity_info" in warning
    assert warning.count("60 seconds") == 1

    result: dict[str, Any] = {}
    await include_core_contract(component_core_client, result, "energy/save_prefs")
    assert result["core_contract"]["status"] == "unavailable"
    assert result["warnings"] == [during["error"]["message"]]

    component_commands.async_register_commands(hass)
    assert not {"partial", "warnings"} & (await tools.ha_get_entity()).keys()


@BOTH_SETTINGS
@pytest.mark.usefixtures("core_registries")
async def test_a_failed_reconnect_after_startup_never_establishes_absence(
    hass: HomeAssistant, core_client: HomeAssistantClient, fallback: bool
) -> None:
    await _installed(hass)
    async_expose_entity(hass, "conversation", "light.lamp", True)
    during = await rejected_call_body(get_component_caps(core_client))
    assert during["error"]["code"] == "COMPONENT_STARTING"

    with patch.object(
        component_api,
        "get_websocket_client",
        AsyncMock(side_effect=HomeAssistantConnectionError("link down")),
    ):
        partial = await EntityTools(core_client).ha_get_entity()
        assert partial["partial"] and "settings" in partial
        assert "link down" in str(partial["warnings"])

        body = await rejected_call_body(get_component_caps(core_client))
    assert body["error"]["code"] == "CONNECTION_FAILED"

    component_commands.async_register_commands(hass)
    assert await get_component_caps(core_client) is not None


@pytest.mark.parametrize("mode", ["safe_mode", "recovery_mode"])
async def test_safe_or_recovery_mode_is_not_reported_as_startup(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    """Core loads no custom integration in either mode, so a retry never helps."""
    await _installed(hass)
    monkeypatch.setattr(hass.config, mode, True)

    body = await rejected_call_body(get_component_caps(core_client))

    assert body["error"]["code"] == "COMPONENT_NOT_LOADED"
    assert "60 seconds" not in str(body)


async def test_an_entry_core_never_reached_is_a_failed_setup(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core finished starting and left the entry not loaded, as it does when
    the integration fails to import: no retry sets it up."""
    await _installed(hass)
    hass.set_state(CoreState.running)

    body = await rejected_call_body(get_component_caps(core_client))

    assert body["error"]["code"] == "COMPONENT_SETUP_FAILED"
    assert "Repairs" in body["error"]["message"]
    assert "60 seconds" not in str(body)


async def test_setup_finishing_between_the_reads_is_not_a_failed_setup(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry loads after it was read and before Core's state is."""
    assert await async_setup_component(hass, "config", {})
    entry = MockConfigEntry(domain="ha_mcp_tools")
    entry.add_to_hass(hass)
    core_config = Config.as_dict

    with patch.object(
        core_client, "list_config_entries", wraps=core_client.list_config_entries
    ) as reads:

        def loaded_by_now(config: Config) -> dict[str, Any]:
            if reads.await_count:
                entry.mock_state(hass, ConfigEntryState.LOADED)
            return core_config(config)

        monkeypatch.setattr(Config, "as_dict", loaded_by_now)
        body = await rejected_call_body(get_component_caps(core_client))

    assert reads.await_count == 2
    assert body["error"]["code"] == "COMPONENT_STARTING"


@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_reports_a_refused_first_connection(
    core_client: HomeAssistantClient,
) -> None:
    """Nothing was sent, so the answer is not that Core lacks the command."""
    with patch.object(
        component_api,
        "get_websocket_client",
        AsyncMock(side_effect=HomeAssistantConnectionError("Connection refused")),
    ):
        body = await rejected_call_body(get_component_caps(core_client))

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "Connection refused" in str(body)
    assert "does not know it" not in str(body)


@pytest.mark.usefixtures("core_registries")
async def test_a_failed_setup_points_to_repairs_instead_of_retrying(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = add_server_entry(hass)
    monkeypatch.setattr(yaml_rt, "BUNDLE_ERROR", ImportError("damaged bundle"))
    assert not await set_up(hass, entry)

    body = await rejected_call_body(get_component_caps(core_client))
    assert body["error"]["code"] == "COMPONENT_SETUP_FAILED"
    assert "Repairs" in body["error"]["message"]
    assert "60 seconds" not in str(body)
    problem = await component_api.component_problem(core_client, None)
    assert problem == body["error"]["message"]


@pytest.mark.parametrize("disabled", [False, True], ids=["no entry", "disabled"])
async def test_without_an_enabled_entry_no_component_is_installed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, disabled: bool
) -> None:
    """Commands that do not answer and no enabled config entry: no component
    is installed, so the caller takes its route without one."""
    if disabled:
        await _installed(hass, disabled_by=ConfigEntryDisabler.USER)
    else:
        assert await async_setup_component(hass, "config", {})
    remove_commands(hass, "ha_mcp_tools/info")

    assert await get_component_caps(component_core_client) is None


async def test_a_failed_entry_read_is_not_an_absent_component(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """A failed entry lookup cannot establish absence or authorize a write."""
    await _installed(hass)
    await get_component_caps(component_core_client)
    remove_commands(hass, "ha_mcp_tools/info")
    await _restart_core(component_core_client)

    component_core_client.list_config_entries = AsyncMock(  # type: ignore[method-assign]
        side_effect=HomeAssistantConnectionError("connection lost")
    )
    with pytest.raises(ComponentDiscoveryError, match="connection lost"):
        await get_component_caps(component_core_client, strict=True)
    component_commands.async_register_commands(hass)

    assert isinstance(await get_component_caps(component_core_client), ComponentCaps)


async def test_a_command_the_component_does_not_advertise_is_not_sent(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A component from before ``registry_fields`` is installed: it is refused
    as outdated and sent nothing."""
    older_component(monkeypatch, "registry_fields")

    with received(hass, "ha_mcp_tools/registry_fields") as seen:
        body = await rejected_call_body(
            ask_component(component_core_client, "registry_fields", registry="label")
        )

    assert body["error"]["code"] == "COMPONENT_OUTDATED"
    assert not seen["ha_mcp_tools/registry_fields"]


async def test_unknown_command_invalidates_caps_without_diagnosing_an_update(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Only the next handshake can identify an entry that is starting."""
    await _installed(hass)
    await get_component_caps(component_core_client)
    remove_commands(hass, "ha_mcp_tools/info", "ha_mcp_tools/overview")

    refusal = await rejected_call_body(ask_component(component_core_client, "overview"))
    assert refusal["ha_error_code"] == "unknown_command"
    assert "Update" not in str(refusal)
    during = await rejected_call_body(get_component_caps(component_core_client))
    assert during["error"]["code"] == "COMPONENT_STARTING"


@contextmanager
def _signed_in(ha_token: str) -> Iterator[None]:
    """An OAuth request of the user whose Home Assistant token is ``ha_token``."""
    user = AuthenticatedUser(
        AccessToken(
            token="mcp-access-token",
            client_id="mcp-client",
            scopes=[],
            claims={"ha_token": ha_token},
        )
    )
    reset = auth_context_var.set(user)
    try:
        yield
    finally:
        auth_context_var.reset(reset)


@pytest.fixture
async def oauth_proxy(
    core_client: HomeAssistantClient,
) -> AsyncIterator[OAuthProxyClient]:
    """The server's OAuth client: one object naming each request's own client."""
    proxy = OAuthProxyClient(core_client.base_url)
    try:
        yield proxy
    finally:
        await proxy.close()


async def test_each_oauth_user_is_probed_once_however_requests_alternate(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    oauth_proxy: OAuthProxyClient,
    hass_access_token: str,
    hass_owner_user: MockUser,
) -> None:
    owner = await hass.auth.async_create_refresh_token(hass_owner_user, CLIENT_ID)
    tokens = [hass_access_token, hass.auth.async_create_access_token(owner)]

    with received(hass, "ha_mcp_tools/info") as seen:
        for token in [*tokens, *tokens, tokens[0]]:
            with _signed_in(token):
                assert isinstance(await get_component_caps(oauth_proxy), ComponentCaps)

    assert len(seen["ha_mcp_tools/info"]) == 2


async def test_a_non_admins_refused_probe_leaves_the_admins_caps(
    component_core_client: HomeAssistantClient,
    oauth_proxy: OAuthProxyClient,
    hass_access_token: str,
    hass_read_only_access_token: str,
) -> None:
    """``info`` is admin-only: a non-admin's refused probe must not fail the
    administrator's strict reads for the failure window."""
    with _signed_in(hass_access_token):
        admin_caps = await get_component_caps(oauth_proxy, strict=True)
    with (
        _signed_in(hass_read_only_access_token),
        pytest.raises(ComponentDiscoveryError),
    ):
        await get_component_caps(oauth_proxy, strict=True)

    with _signed_in(hass_access_token):
        assert await get_component_caps(oauth_proxy, strict=True) is admin_caps
        assert component_probe_auth_kind(oauth_proxy) is None


@asynccontextmanager
async def _failing_info(
    failure: str, hass: HomeAssistant, client: HomeAssistantClient
) -> AsyncIterator[type[BaseException] | None]:
    """``info`` fails as ``failure`` meanwhile; yields the error the probe meets."""
    socket = await pooled_socket(client)
    if failure == "connection":
        with dropped_on(hass, "ha_mcp_tools/info", socket):
            yield HomeAssistantConnectionError
    elif failure == "command":
        # The component's handler fails, and Core answers with an error.
        with patch.object(
            Config,
            "time_zone",
            new_callable=PropertyMock,
            create=True,
            side_effect=RuntimeError("core drift"),
        ):
            yield HomeAssistantCommandError
    elif failure == "unexpected":
        # A close seen while sending is re-raised as it is, not as Home
        # Assistant's error.
        with patch.object(
            socket,
            "send_command",
            AsyncMock(side_effect=ConnectionClosedError(None, None)),
        ):
            yield ConnectionClosedError
    elif failure == "malformed":
        with patch.object(component_commands, "SCHEMA_VERSION", "one"):
            yield None
    else:
        with patch.object(
            component_commands, "CAPABILITIES", [*component_commands.CAPABILITIES, 17]
        ):
            yield None


@pytest.mark.parametrize("failure", ["command", "malformed"])
@TICKING
async def test_a_handshake_home_assistant_answered_badly_is_the_components_failure(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    freezer: TickingDateTimeFactory,
    failure: str,
) -> None:
    """An ``info`` that errors or comes back malformed is an installed
    component that fails, never one that is not installed; it is asked again
    once the window has passed."""
    client = component_core_client
    async with _failing_info(failure, hass, client):
        body = await rejected_call_body(get_component_caps(client))
        probed = datetime.now(UTC)
        cached = await rejected_call_body(get_component_caps(client, strict=True))
        assert cached == body

    if failure == "command":
        assert body["ha_error_code"]
    else:
        assert body["error"]["code"] == "INTERNAL_ERROR"
        assert "ha_report_issue" in str(body)
        result: dict[str, Any] = {}
        await include_core_contract(client, result, "energy/save_prefs")
        assert "ha_report_issue" in str(result["warnings"])
    assert not re.search(r"\b(update|reload|restart)\b", str(body), re.I)
    _at(freezer, probed, FAILURE_WINDOW_S + 1)
    assert component_supports(await get_component_caps(client), "search")


@pytest.mark.parametrize("failure", ["command", "malformed", "unregistered"])
@pytest.mark.usefixtures("embedded")
async def test_the_embedded_server_never_says_to_update_the_component_it_ships_in(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, failure: str
) -> None:
    """A handshake that fails in the embedded server is only reported: the
    server is the component's own build, so no update, reload or restart is
    known to fix it."""
    if failure == "unregistered":
        await _installed(hass)
        remove_commands(hass, "ha_mcp_tools/info")
        body = await rejected_call_body(get_component_caps(component_core_client))
    else:
        async with _failing_info(failure, hass, component_core_client):
            body = await rejected_call_body(get_component_caps(component_core_client))

    error = body["error"]
    if failure == "command":
        assert body["ha_error_code"]
    elif failure == "unregistered":
        assert error["code"] == "COMPONENT_STARTING"
        assert "60 seconds" in error["message"]
    else:
        assert error["code"] == "INTERNAL_ERROR"
        assert "ha_report_issue" in str(error)
    assert error["message"] == error["message"].strip()
    assert not re.search(r"\b(update|reload|restart)\b", error["message"], re.I)


async def test_a_malformed_capability_list_is_reported_instead_of_routed(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    async with _failing_info("malformed_caps", hass, component_core_client):
        body = await rejected_call_body(get_component_caps(component_core_client))

    assert body["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize("failure", ["connection", "unexpected"])
async def test_strict_callers_keep_the_original_transport_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, failure: str
) -> None:
    """Writes must not proceed on an inconclusive handshake."""
    async with _failing_info(failure, hass, component_core_client) as error:
        with pytest.raises(ComponentDiscoveryError) as fresh:
            await get_component_caps(component_core_client, strict=True)
        assert error is not None and isinstance(fresh.value.__cause__, error)
    assert component_supports(
        await get_component_caps(component_core_client, strict=True), "search"
    )


async def test_a_component_without_a_command_is_outdated_not_a_failed_probe(
    component_core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict discovery refuses a partial handshake before any command."""
    older_component(monkeypatch, "dashboard_edit")
    body = await rejected_call_body(
        get_component_caps(component_core_client, strict=True)
    )
    assert body["error"]["code"] == "COMPONENT_OUTDATED"
    assert body["capability"] == "dashboard_edit"


@TICKING
async def test_a_refused_probe_is_a_permission_refusal_until_one_succeeds(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    read_only_client: HomeAssistantClient,
    hass_read_only_user: MockUser,
    freezer: TickingDateTimeFactory,
) -> None:
    """A fire tool stops before sending with a token Core refused; the mark
    goes once the user may use the component."""
    await rejected_call_body(get_component_caps(read_only_client))
    probed = datetime.now(UTC)
    assert component_probe_auth_kind(read_only_client) == "permission"

    await hass.auth.async_update_user(hass_read_only_user, group_ids=[GROUP_ID_ADMIN])
    _at(freezer, probed, FAILURE_WINDOW_S + 1)

    assert await get_component_caps(read_only_client) is not None
    assert component_probe_auth_kind(read_only_client) is None


# Core closes a socket whose token it refused; the client's close reply then
# re-arms aiohttp's heartbeat timer on that closed server socket, which nothing
# cancels.
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_rejected_token_is_marked_as_a_token_rejection(
    core_client: HomeAssistantClient,
) -> None:
    client = HomeAssistantClient(
        base_url=core_client.base_url, token="not-a-token", verify_ssl=False
    )
    try:
        with pytest.raises(HomeAssistantCommandNotSent) as refused:
            await get_component_caps(client)
        assert isinstance(refused.value.__cause__, HomeAssistantAuthError)
        assert component_probe_auth_kind(client) == "token"
    finally:
        await client.close()
