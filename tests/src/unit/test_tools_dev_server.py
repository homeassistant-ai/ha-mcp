"""``ha_dev_manage_server``: info and restart, on a real ``hass``.

The component's server entry is a real config entry and its options flow is
the component's own, opened over Core's REST API.
``test_ha_dev_server_entry_component_routing.py`` covers how the entry is found.
"""

import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.const import EVENT_CALL_SERVICE
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.http import current_request
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_capture_events

from custom_components.ha_mcp_tools import bundled_server
from custom_components.ha_mcp_tools.const import DOMAIN
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools import tools_dev
from ha_mcp.tools.tools_dev import DevTools

from ._component_frames import older_component
from ._core_setup import with_config_component
from ._dev_tool_env import _isolated_env as _isolated_env
from ._server_entry import add_server_entry, replace_server, set_up
from ._tools_addons_core import outwait, timers
from ._tools_dev_core import Supervisor
from ._tools_dev_core import supervisor as supervisor
from ._ws_transport import until

DEV_LOGGER = "ha_mcp.tools.tools_dev"


@pytest.fixture
async def client(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> HomeAssistantClient:
    """The server's client with the component; ``config`` serves the flows."""
    return await with_config_component(hass, component_core_client)


@pytest.fixture
async def entries(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    """(services entry id, server entry id); ``config`` serves their flows."""
    assert await async_setup_component(hass, "config", {})
    older_component(monkeypatch, "server_entry")
    services = MockConfigEntry(domain=DOMAIN, data={}, options={})
    services.add_to_hass(hass)
    return services.entry_id, add_server_entry(hass).entry_id


@pytest.fixture
def embedded(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tool runs in the component's in-process server, with no flush wait."""
    monkeypatch.setenv("HA_MCP_EMBEDDED", "1")
    monkeypatch.setattr(tools_dev, "SELF_ACTION_FLUSH_DELAY_S", 0)


class TestInfo:
    async def test_a_standalone_server_reports_itself_and_home_assistant(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        assert await async_setup_component(hass, "config", {})
        result = await DevTools(core_client).ha_dev_manage_server(action="info")
        data = result["data"]
        assert data["deployment_mode"] == "standalone"
        assert data["ha_version"] == HA_VERSION
        assert data["component_server_entry"] is None
        assert data["server_version"]

    @pytest.mark.usefixtures("embedded")
    @pytest.mark.parametrize(
        ("comment", "source", "warned"),
        [
            # Downloaded, not yet restarted: the archive on disk is another build.
            (b"inventory-digest 0123abcd", "0123abcd", True),
            (b"inventory-digest feedc0de", "feedc0de", False),
            # An archive built before the source was recorded.
            (b"inventory-digest", None, False),
        ],
    )
    async def test_the_embedded_server_reports_the_source_it_was_built_from(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        comment: bytes,
        source: str | None,
        warned: bool,
    ) -> None:
        """A source-branch download shows master's tree here, not the branch's."""
        with ZipFile(tmp_path / "private-imports.zip", "w") as overlay:
            overlay.comment = comment
        monkeypatch.setattr(bundled_server, "BUNDLE", tmp_path)
        monkeypatch.setattr(bundled_server, "RUNNING_SERVER_SOURCE", "feedc0de")

        result = await DevTools(core_client).ha_dev_manage_server(action="info")

        assert result["data"]["running_server_source"] == "feedc0de"
        assert result["data"]["installed_server_source"] == source
        assert any("built from other source" in w for w in result["warnings"]) is warned

    @pytest.mark.legacy_component_fallback
    async def test_info_reports_the_server_entry_and_closes_every_probe_flow(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        entries: tuple[str, str],
    ) -> None:
        """The services entry's informational form and the server entry's
        options form are both opened to tell them apart; neither may be
        left open, or every info call leaks a flow."""
        result = await DevTools(component_core_client).ha_dev_manage_server(
            action="info"
        )
        entry = result["data"]["component_server_entry"]
        assert entry["entry_id"] == entries[1]
        assert hass.config_entries.options.async_progress() == []

    async def test_info_says_the_entry_is_not_the_server_answering(
        self, hass: HomeAssistant, client: HomeAssistantClient
    ) -> None:
        """A standalone server identifies a separate embedded entry."""
        add_server_entry(hass)
        result = await DevTools(client).ha_dev_manage_server(action="info")
        role = result["data"]["component_server_entry"]["role"]
        assert "separate" in role
        assert result["data"]["component_server_entry"]["entry_id"]

    async def test_info_warns_when_home_assistant_does_not_answer(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        assert await async_setup_component(hass, "config", {})
        monkeypatch.setattr(
            core_client,
            "get_config",
            AsyncMock(side_effect=HomeAssistantConnectionError("api down")),
        )
        result = await DevTools(core_client).ha_dev_manage_server(action="info")
        assert result["success"] is True
        assert any("HA version" in w for w in result["warnings"])

    async def test_info_shows_the_startup_note_once_as_plain_text(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """The optional entry read must not put a JSON error in the warning."""
        hass.set_state(CoreState.starting)
        assert await async_setup_component(hass, "config", {})
        add_server_entry(hass)

        result = await DevTools(core_client).ha_dev_manage_server(action="info")

        assert result["success"] is True
        [warning] = result["warnings"]
        assert "starting" in warning
        assert warning.count("60 seconds") == 1
        assert "{" not in warning

    async def test_info_warns_when_the_entry_cannot_be_looked_up(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """Without Core's ``config`` integration the entries cannot be listed:
        a warning, not a failed report."""
        result = await DevTools(core_client).ha_dev_manage_server(action="info")
        assert result["success"] is True
        assert any("component server entry" in w for w in result["warnings"])
        assert result["data"]["server_version"]

    @pytest.mark.legacy_component_fallback
    async def test_an_entry_whose_flow_will_not_open_is_skipped(
        self,
        hass: HomeAssistant,
        component_core_client: HomeAssistantClient,
        entries: tuple[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Core refuses the services entry's flow; the probe keeps going."""
        services_id, server_id = entries
        open_flow = config_entries.OptionsFlowManager.async_create_flow

        async def refuse_services(
            manager: config_entries.OptionsFlowManager, handler_key: str, **kw: Any
        ) -> Any:
            if handler_key == services_id:
                raise data_entry_flow.UnknownHandler
            return await open_flow(manager, handler_key, **kw)

        monkeypatch.setattr(
            config_entries.OptionsFlowManager, "async_create_flow", refuse_services
        )
        result = await DevTools(component_core_client).ha_dev_manage_server(
            action="info"
        )
        assert result["data"]["component_server_entry"]["entry_id"] == server_id


@pytest.fixture
def service_calls(hass: HomeAssistant) -> list[Event]:
    """Every service call Core receives."""
    return async_capture_events(hass, EVENT_CALL_SERVICE)


def _reloads(calls: list[Event]) -> list[dict[str, Any]]:
    """What each ``homeassistant.reload_config_entry`` call asked for."""
    return [
        call.data["service_data"]
        for call in calls
        if (call.data["domain"], call.data["service"])
        == ("homeassistant", "reload_config_entry")
    ]


@pytest.fixture
async def running_entry(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> MockConfigEntry:
    """A loaded server entry; ``homeassistant`` provides the reload service."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "config", {})
    replace_server(monkeypatch)
    entry = add_server_entry(hass)
    assert await set_up(hass, entry)
    return entry


@pytest.fixture
def dev_log(caplog: pytest.LogCaptureFixture) -> Iterator[pytest.LogCaptureFixture]:
    with caplog.at_level(logging.INFO, logger=DEV_LOGGER):
        yield caplog


def _dev_records(
    log: pytest.LogCaptureFixture, level: int = logging.DEBUG
) -> list[logging.LogRecord]:
    return [r for r in log.records if r.name == DEV_LOGGER and r.levelno >= level]


def _logged(log: pytest.LogCaptureFixture, text: str) -> bool:
    return any(text in r.getMessage() for r in _dev_records(log))


class TestRestart:
    async def test_a_standalone_server_must_be_restarted_from_outside(
        self, core_client: HomeAssistantClient
    ) -> None:
        with pytest.raises(ToolError, match="standalone"):
            await DevTools(core_client).ha_dev_manage_server(action="restart")

    @pytest.mark.usefixtures("embedded")
    async def test_embedded_without_a_server_entry_says_so(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        assert await async_setup_component(hass, "config", {})
        with pytest.raises(ToolError, match="server entry"):
            await DevTools(core_client).ha_dev_manage_server(action="restart")

    @pytest.mark.usefixtures("embedded")
    async def test_embedded_restart_reloads_through_the_shielded_service(
        self,
        core_client: HomeAssistantClient,
        running_entry: MockConfigEntry,
        service_calls: list[Event],
        dev_log: pytest.LogCaptureFixture,
    ) -> None:
        """Regression: POSTing ``/config/config_entries/entry/{id}/reload``
        wedged the entry. That handler is unshielded and aiohttp cancels it
        when the unload kills the client sending it, leaving the entry in
        ``UNLOAD_IN_PROGRESS`` until Home Assistant restarts. Only the
        ``homeassistant.reload_config_entry`` service handler is shielded."""
        result = await DevTools(core_client).ha_dev_manage_server(action="restart")
        assert result["data"]["scheduled"] is True
        assert result["data"]["mode"] == "embedded"

        await until(lambda: _logged(dev_log, "requested"))
        assert _reloads(service_calls) == [{"entry_id": running_entry.entry_id}]

    @pytest.mark.usefixtures("embedded")
    async def test_a_reload_that_tears_down_its_own_connection_is_no_error(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        running_entry: MockConfigEntry,
        dev_log: pytest.LogCaptureFixture,
    ) -> None:
        """Losing the reply is how a successful self-restart ends: the reload
        stops the worker owning the client, so the answer never arrives.
        Logged at WARNING, which Home Assistant shows for this package."""

        @callback
        def drop_the_connection(event: Event) -> None:
            if event.data["service"] == "reload_config_entry":
                request = current_request.get()
                assert request is not None
                assert request.transport is not None
                request.transport.abort()

        hass.bus.async_listen(EVENT_CALL_SERVICE, drop_the_connection)
        await DevTools(core_client).ha_dev_manage_server(action="restart")

        await until(lambda: _logged(dev_log, "tore down this"))
        await hass.async_block_till_done()
        assert [r.levelno for r in _dev_records(dev_log, logging.WARNING)] == [
            logging.WARNING
        ]

    @pytest.mark.usefixtures("embedded")
    async def test_a_reload_that_never_reached_home_assistant_is_an_error(
        self,
        core_client: HomeAssistantClient,
        running_entry: MockConfigEntry,
        service_calls: list[Event],
        dev_log: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The entry may be left un-reloaded, so this stays loud."""
        await DevTools(core_client).ha_dev_manage_server(action="restart")
        monkeypatch.setattr(
            core_client,
            "call_service",
            AsyncMock(side_effect=HomeAssistantConnectionError("refused")),
        )

        await until(lambda: bool(_dev_records(dev_log, logging.ERROR)))
        assert _reloads(service_calls) == []

    async def test_an_add_on_asks_the_supervisor_to_restart_it(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        supervisor: Supervisor,
    ) -> None:
        armed_before = timers(hass)
        result = await DevTools(core_client).ha_dev_manage_server(action="restart")
        assert result["data"]["mode"] == "addon"
        assert result["data"]["scheduled"] is True
        # The restart waits for this response to flush: skip that on Core's clock.
        await outwait(hass, 0, 1, armed_before)
        await until(lambda: supervisor.restarts == 1)
