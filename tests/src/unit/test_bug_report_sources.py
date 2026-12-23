"""ha_report_issue's identifier and install collectors, on a real Core.

The report redacts this instance's own hostnames and addresses, read from
Core's ``network/url`` and ``network`` commands, and states the install from
``system_health/info``. Core's network adapters come from ``ifaddr`` in a unit
test, so a test that needs particular adapters gives Core its own.
"""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import ifaddr
import pytest
from aiohttp import web
from homeassistant.components.homeassistant import system_health as core_health
from homeassistant.components.network import async_reload_adapters
from homeassistant.const import KEY_DATA_LOGGING
from homeassistant.core import HomeAssistant
from homeassistant.core_config import async_process_ha_core_config
from homeassistant.helpers.system_info import async_get_system_info
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.client.websocket_client import DEFAULT_COMMAND_WAIT_TIMEOUT
from ha_mcp.config import reset_global_settings
from ha_mcp.tools import bug_report_sources, system_health_sections
from ha_mcp.tools.bug_report_redaction import KnownIdentifiers
from ha_mcp.tools.bug_report_sources import (
    collect_known_identifiers,
    fetch_system_information,
)
from ha_mcp.tools.tools_bug_report import BugReportTools
from ha_mcp.utils.usage_logger import log_tool_call

from ._command_faults import unanswered
from ._core_client import refused_url
from ._gateway import Gateway
from ._gateway import gateway as gateway
from ._gateway import gateway_client as gateway_client
from ._nabu_casa import log_in_to_nabu_casa
from ._report_issue import report_issue, report_line, set_up_system_health
from ._tools_addons_core import options_refusal

ETH0 = ifaddr.Adapter(
    "eth0",
    "eth0",
    [
        ifaddr.IP("192.168.1.150", 24, "eth0"),
        ifaddr.IP(("fe80::364d:ad1c:8b5b:e0f5", 0, 2), 64, "eth0"),
    ],
    index=2,
)
LOOPBACK = ifaddr.Adapter(
    "lo",
    "lo",
    [ifaddr.IP("127.0.0.1", 8, "lo"), ifaddr.IP(("::1", 0, 0), 128, "lo")],
    index=1,
)


async def _set_up_network(hass: HomeAssistant, *adapters: ifaddr.Adapter) -> None:
    """Set up ``network`` with these interfaces.

    ``http`` has already loaded Core's adapters from the plugin's own
    ``ifaddr`` answer, so Core reloads them, as when the host's interfaces
    change.
    """
    assert await async_setup_component(hass, "network", {})
    with patch(
        "homeassistant.components.network.util.ifaddr.get_adapters",
        return_value=list(adapters),
    ):
        await async_reload_adapters(hass)


class TestCollectKnownIdentifiers:
    async def test_reads_core_urls_and_adapter_addresses(
        self,
        hass: HomeAssistant,
        hass_storage: dict[str, Any],
        core_client: HomeAssistantClient,
    ) -> None:
        await _set_up_network(hass, LOOPBACK, ETH0)
        await hass.config.async_update(
            internal_url="http://172.17.0.3:8123",
            external_url="https://Home.Example.org",
        )

        await log_in_to_nabu_casa(hass, hass_storage, "https://abc.ui.nabu.casa")

        with patch.object(
            core_client,
            "send_websocket_message",
            wraps=core_client.send_websocket_message,
        ) as sent:
            identifiers, warning = await collect_known_identifiers(core_client)

        assert warning is None
        # The client's own base URL is loopback, like the lo adapter: neither
        # identifies anybody.
        assert identifiers == KnownIdentifiers(
            hosts=frozenset({"home.example.org", "abc.ui.nabu.casa"}),
            addresses=frozenset(
                {"172.17.0.3", "192.168.1.150", "fe80::364d:ad1c:8b5b:e0f5"}
            ),
        )
        # Every identifier read carries its own short deadline (#2916 review),
        # well under the client's default command wait.
        waits = [call.args[0]["_wait_timeout"] for call in sent.await_args_list]
        assert len(waits) == 2
        assert all(0 < wait < DEFAULT_COMMAND_WAIT_TIMEOUT for wait in waits)

    async def test_loopback_and_single_label_hosts_stay_readable(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A single-label name (``homeassistant``, or ``supervisor`` in the
        app's proxy URL) is generic: redacting it would blank every mention of
        the word in the logs."""
        await _set_up_network(hass, LOOPBACK)
        await hass.config.async_update(internal_url="http://homeassistant:8123")

        identifiers, warning = await collect_known_identifiers(core_client)

        assert warning is None
        assert identifiers == KnownIdentifiers()

    async def test_absolute_fqdn_is_stored_without_its_trailing_dot(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await _set_up_network(hass)
        await hass.config.async_update(internal_url="http://ha.example.net.:8123")

        identifiers, _ = await collect_known_identifiers(core_client)

        assert identifiers.hosts == frozenset({"ha.example.net"})

    async def test_dropped_url_read_still_reads_the_adapters(
        self,
        hass: HomeAssistant,
        gateway: Gateway,
        gateway_client: HomeAssistantClient,
    ) -> None:
        """The two reads are independent: a transient failure of one must not
        drop what the other would have contributed."""
        await _set_up_network(hass, ETH0)
        gateway.drops.add("network/url")

        identifiers, warning = await collect_known_identifiers(gateway_client)

        assert identifiers == KnownIdentifiers(
            addresses=frozenset({"192.168.1.150", "fe80::364d:ad1c:8b5b:e0f5"})
        )
        assert warning is not None
        assert "network/url: " in warning
        assert "network: " not in warning

    async def test_a_read_that_never_answers_is_abandoned_at_the_deadline(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A read that hangs cannot stall the report. The client's socket is
        opened first, so only the hung read can reach the deadline."""
        await _set_up_network(hass, ETH0)
        await hass.config.async_update(external_url="https://home.example.org")
        await core_client.send_websocket_message({"type": "network/url"})
        monkeypatch.setattr(bug_report_sources, "IDENTIFIER_READ_DEADLINE_S", 1.0)
        never = asyncio.Event()

        async def adapters_never_load(hass: HomeAssistant) -> None:
            await never.wait()

        try:
            with patch(
                "homeassistant.components.network.websocket.async_get_network",
                adapters_never_load,
            ):
                identifiers, warning = await collect_known_identifiers(core_client)
        finally:
            never.set()

        assert identifiers.hosts == frozenset({"home.example.org"})
        assert warning is not None
        assert "network: TimeoutError" in warning

    async def test_refused_adapter_read_keeps_the_urls_and_warns(
        self, hass: HomeAssistant, read_only_client: HomeAssistantClient
    ) -> None:
        """``network`` is admin-only in Core while ``network/url`` is not, so a
        non-admin token must still get the URL hosts redacted."""
        await _set_up_network(hass, ETH0)
        await hass.config.async_update(internal_url="http://172.17.0.3:8123")

        identifiers, warning = await collect_known_identifiers(read_only_client)

        assert identifiers == KnownIdentifiers(addresses=frozenset({"172.17.0.3"}))
        assert warning is not None
        assert "network: unauthorized" in warning

    async def test_no_answer_keeps_the_configured_host(self) -> None:
        """The server's own Home Assistant host needs no read, so it is redacted
        even when the WebSocket is down; the exception text may name that host,
        so the warning never echoes it."""
        client = HomeAssistantClient(
            base_url="http://ha.example.net:8123", token="token", verify_ssl=False
        )
        try:
            with patch.object(
                client,
                "send_websocket_message",
                AsyncMock(
                    side_effect=HomeAssistantConnectionError(
                        "cannot reach ha.example.net"
                    )
                ),
            ):
                identifiers, warning = await collect_known_identifiers(client)
        finally:
            await client.close()

        assert identifiers == KnownIdentifiers(hosts=frozenset({"ha.example.net"}))
        assert warning is not None
        assert (
            "network/url: HomeAssistantConnectionError; "
            "network: HomeAssistantConnectionError" in warning
        )
        assert "ha.example.net" not in warning

    async def test_malformed_configured_url_is_skipped(self) -> None:
        """A malformed server URL gets no answer and has no host to redact;
        the collector still returns instead of raising."""
        client = HomeAssistantClient(
            base_url="http://[bad:8123", token="token", verify_ssl=False
        )
        try:
            identifiers, warning = await collect_known_identifiers(client)
        finally:
            await client.close()

        assert identifiers == KnownIdentifiers()
        assert warning is not None


class TestFetchSystemInformation:
    async def test_keeps_install_facts_and_drops_personal_ones(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_system_health(hass)
        info = await async_get_system_info(hass)

        information = await fetch_system_information(core_client)

        assert isinstance(information, dict)
        assert "hassio" not in information
        install = information["homeassistant"]
        for fact in ("installation_type", "os_name", "os_version", "python_version"):
            assert install[fact] == info[fact]
        for personal in ("user", "config_dir", "timezone"):
            assert personal not in install

    async def test_a_fact_core_adds_reaches_the_report(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A list of the known fields would drop what the next release shows."""
        await set_up_system_health(hass)
        core_info = core_health.system_health_info

        async def newer_core(hass: HomeAssistant) -> dict[str, Any]:
            return {**await core_info(hass), "kernel_flavor": "longterm"}

        with patch.object(core_health, "system_health_info", newer_core):
            report = await report_issue(core_client)

        assert "kernel_flavor=longterm" in report_line(report, "Home Assistant Install")

    async def test_an_install_fact_loses_this_instances_own_host(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """A failed check can name the URL it asked."""
        assert await async_setup_component(hass, "network", {})
        await async_process_ha_core_config(
            hass, {"internal_url": "http://nas.example:8123"}
        )
        await set_up_system_health(hass)
        core_info = core_health.system_health_info

        async def failed_check(hass: HomeAssistant) -> dict[str, Any]:
            return {**await core_info(hass), "reach": "no answer from nas.example"}

        with patch.object(core_health, "system_health_info", failed_check):
            report = await report_issue(core_client)

        line = report_line(report, "Home Assistant Install")
        assert "reach=no answer from [HA_HOST]" in line

    async def test_unanswered_system_health_does_not_hold_up_the_report(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#2279 was a report that hung for 15 minutes on one slow read."""
        await set_up_system_health(hass)
        monkeypatch.setattr(system_health_sections, "HEALTH_DEADLINE_SECONDS", 0.2)

        async with unanswered(hass, "system_health/info", monkeypatch):
            async with asyncio.timeout(5):
                information = await fetch_system_information(core_client)

        assert information == "system_health/info: TimeoutError"

    async def test_unserved_system_health_is_named_with_cores_code(
        self, core_client: HomeAssistantClient
    ) -> None:
        information = await fetch_system_information(core_client)

        assert information == "system_health/info: unknown_command"

    async def test_unreachable_websocket_is_named(
        self, hass_access_token: str, socket_enabled: None
    ) -> None:
        client = HomeAssistantClient(
            base_url=refused_url(),
            token=hass_access_token,
            verify_ssl=False,
        )
        try:
            information = await fetch_system_information(client)
        finally:
            await client.close()

        assert information == "system_health/info: HomeAssistantConnectionError"


@pytest.fixture
def log_file(hass: HomeAssistant, tmp_path: Path) -> Path:
    """The file Core serves as its error log; asked for before ``core_client``,
    whose ``api`` setup only serves the log when Core knows the file."""
    path = tmp_path / "home-assistant.log"
    path.write_text(
        "2026-10-30 ERROR (MainThread) [custom] Lost 172.17.0.3 link\n",
        encoding="utf-8",
    )
    hass.data[KEY_DATA_LOGGING] = str(path)
    return path


async def _set_up_reporting_core(hass: HomeAssistant) -> None:
    """Load the services the report consults, including the real system info."""
    await _set_up_network(hass, ETH0)
    await hass.config.async_update(internal_url="http://172.17.0.3:8123")
    await set_up_system_health(hass)


class TestReport:
    """A bare address of this instance has no network context the regex rules
    can see, so before the known-identifier pass it reached the report."""

    async def test_bare_known_address_is_redacted_in_every_log(
        self,
        hass: HomeAssistant,
        log_file: Path,
        core_client: HomeAssistantClient,
    ) -> None:
        await _set_up_reporting_core(hass)
        log_tool_call(
            "ha_call_service",
            {},
            execution_time_ms=5,
            success=False,
            error_message="Setup failed for 172.17.0.3",
        )

        result = await BugReportTools(core_client).ha_report_issue(
            report_type="runtime_bug"
        )

        body = result["issue_body"]
        assert "172.17.0.3" not in body
        assert "172.17.0.3" not in result["formatted_report"]
        assert "172.17.0.3" not in result["core_error_log"]
        assert "Lost [IP] link" in body
        assert "Setup failed for [IP]" in body
        info = await async_get_system_info(hass)
        assert f"installation_type={info['installation_type']}" in body
        assert info["python_version"] in body
        assert "warnings" not in result

    async def test_a_cut_through_a_refusal_leaves_no_app_option(
        self,
        hass: HomeAssistant,
        log_file: Path,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The log's end starts inside the refused options, past the words that
        mark them."""
        monkeypatch.setenv("REDACT_SECRETS", "true")
        reset_global_settings()
        refusal = options_refusal(
            {"password": "q7w", "user": "anna"},
            "App core_mosquitto has invalid options: Unknown secret 'pw'",
        )
        filler = "z" * 4985
        await hass.async_add_executor_job(log_file.write_text, f"{refusal}\n{filler}\n")
        await _set_up_reporting_core(hass)

        result = await BugReportTools(core_client).ha_report_issue(
            report_type="runtime_bug"
        )

        assert "truncated" in result["core_error_log"]
        assert filler in result["core_error_log"]
        assert "anna" not in result["core_error_log"]

    async def test_report_reads_the_core_log_through_the_component(
        self,
        hass: HomeAssistant,
        log_file: Path,
        component_core_client: HomeAssistantClient,
    ) -> None:
        await _set_up_reporting_core(hass)
        with patch.object(
            component_core_client,
            "get_error_log",
            AsyncMock(wraps=component_core_client.get_error_log),
        ) as rest:
            result = await BugReportTools(component_core_client).ha_report_issue(
                report_type="runtime_bug"
            )
        assert result["core_error_log"].startswith("2026-10-30 ERROR")
        rest.assert_not_awaited()

    async def test_report_without_the_component_names_its_core_log_reader(
        self, hass: HomeAssistant, log_file: Path, core_client: HomeAssistantClient
    ) -> None:
        await _set_up_reporting_core(hass)
        result = await BugReportTools(core_client).ha_report_issue(
            report_type="runtime_bug"
        )
        notice, _, log = result["core_error_log"].partition("\n")
        assert notice.startswith("[") and notice.endswith("]")
        assert "Lost [IP] link" in log

    async def test_bare_known_address_is_redacted_in_the_app_log(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The app log is scrubbed at fetch time, inside the identifier scope."""

        async def own_logs(request: web.Request) -> web.Response:
            return web.Response(text="INFO ha_mcp: upstream is 172.17.0.3\n")

        supervisor_app = web.Application()
        supervisor_app.router.add_get("/addons/self/logs", own_logs)
        supervisor = await aiohttp_client(supervisor_app)
        monkeypatch.setenv("SUPERVISOR_TOKEN", "supervisor-token")
        monkeypatch.setenv(
            "SUPERVISOR_BASE_URL", str(supervisor.make_url("")).rstrip("/")
        )
        await _set_up_reporting_core(hass)

        result = await BugReportTools(core_client).ha_report_issue(
            report_type="runtime_bug"
        )

        assert "172.17.0.3" not in result["addon_logs"]
        assert "upstream is [IP]" in result["addon_logs"]
        assert "upstream is [IP]" in result["issue_body"]

    async def test_failed_identifier_read_is_reported_not_fatal(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Without ``network`` and ``system_health`` Core rejects both reads."""
        result = await BugReportTools(core_client).ha_report_issue(
            report_type="runtime_bug"
        )

        assert result["success"] is True
        assert len(result["warnings"]) == 1
        assert "network/url" in result["warnings"][0]
        assert "unknown (system_health/info: unknown_command)" in result["issue_body"]
