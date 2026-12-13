"""The logs ha_report_issue puts into a report, and what it scrubs from them.

Home Assistant's own log is served by a real Core; the add-on's log comes from
a Supervisor the test runs at ``SUPERVISOR_BASE_URL``, as an add-on reaches
its own. Every log line is redacted before it is cut, so a secret straddling
the cut cannot survive as an unrecognizable fragment.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest
from aiohttp import web
from freezegun import freeze_time
from homeassistant.components import system_log
from homeassistant.const import KEY_DATA_LOGGING_DISABLED_REASON
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp.utilities.logging import get_logger
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.supervisor_client import make_supervisor_httpx_client
from ha_mcp.tools import bug_report_sources
from ha_mcp.tools.bug_report_redaction import sanitize_log_text
from ha_mcp.utils.usage_logger import log_tool_call

from ._bug_report_core import JWT, record_startup_log, serve_supervisor
from ._bug_report_core import write_error_log as write_error_log
from ._command_faults import dropped_on, pooled_socket
from ._core_client import refused_url
from ._log_tool_calls import set_up_core_logs
from ._report_issue import report_issue, report_line

# A secret path in the shape the server generates for its connect URL.
SECRET_PATH = "/private_T6tSJxqYuTESTtoken"

# Many tokens: far longer than any log cap as written, far shorter once each
# is redacted. Cut first, a fragment of one would survive unredacted.
MANY_TOKENS = "".join(f"token {JWT}\n" for _ in range(100))


def _logs(text: str) -> Any:
    async def own_logs(request: web.Request) -> web.Response:
        return web.Response(text=text)

    return own_logs


class TestHomeAssistantLog:
    async def test_log_reaches_the_report_with_its_secrets_scrubbed(
        self, write_error_log: Callable[[str], None], core_client: HomeAssistantClient
    ) -> None:
        """home-assistant.log carries the auth and integration errors that
        took several rounds to diagnose in #1694, and the secrets next to
        them."""
        write_error_log(
            "invalid authentication from localhost\n"
            "InsecureKeyLengthWarning: The HMAC key is 0 bytes long\n"
            f"Bearer {JWT}\n"
            "token=deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\n"
            "client_secret: kX9pQ4mZ2vL8nR3sT6uW1yA5cB7dF0gH\n"
            "http://user:hunter2@ha:8123/private_axAloe89imJfMt8RgkwuVA\n"
        )

        report = await report_issue(core_client)

        log = report["core_error_log"]
        assert "invalid authentication" in log
        assert "InsecureKeyLengthWarning" in log
        for surface in ("formatted_report", "issue_body"):
            assert "Home Assistant Error Log" in report[surface]
            assert "InsecureKeyLengthWarning" in report[surface]
        for secret in (
            "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
            "kX9pQ4mZ2vL8nR3sT6uW1yA5cB7dF0gH",
            "hunter2",
            "axAloe89imJfMt8RgkwuVA",
        ):
            assert secret not in log
            assert secret not in report["issue_body"]

    async def test_long_log_keeps_its_most_recent_lines(
        self, write_error_log: Callable[[str], None], core_client: HomeAssistantClient
    ) -> None:
        write_error_log("OLDEST_LINE\n" + ("x" * 99 + "\n") * 200 + "TAIL_MARKER\n")

        log = (await report_issue(core_client))["core_error_log"]

        assert "TAIL_MARKER" in log
        assert "OLDEST_LINE" not in log
        assert "truncated" in log

    async def test_unserved_log_says_why_in_its_section(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Core serves no log without a log file. Left out, the section read
        like a log without errors."""
        report = await report_issue(core_client)

        assert "404" in report["core_error_log"]
        for surface in ("formatted_report", "issue_body"):
            section = report[surface].split("Home Assistant Error Log", 1)[1]
            assert report["core_error_log"] in section

    async def test_a_log_home_assistant_was_told_not_to_write_says_so(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        hass.data[KEY_DATA_LOGGING_DISABLED_REASON] = "environment"

        log = (await report_issue(core_client))["core_error_log"]

        assert "environment" in log

    @pytest.mark.parametrize(
        ("logged", "reported"),
        [
            pytest.param(
                "Error handling message: Timeout (timeout) Erika Mustermann from "
                "172.30.32.2 (Mozilla/5.0)",
                "Timeout (timeout) [USER] from [IP] (Mozilla/5.0)",
                id="failed",
            ),
            # Core joins several validation errors with line breaks and quotes
            # the value it was sent.
            pytest.param(
                "Error handling message: expected int at 'a'. Got 'Lamp (old) moved from "
                "attic'\nexpected int at 'b'. Got 'x'\nexpected int at 'c'. Got 'y' (invalid_format) "
                "Erika Mustermann from 172.30.32.2 (Mozilla/5.0)",
                "(old) moved from attic'\nexpected int at 'b'. Got 'x'\nexpected int at 'c'. Got 'y' (invalid_format) [USER] from [IP] (Mozilla/5.0)",
                id="several-errors",
            ),
            pytest.param(
                "Error handling message: Timeout (timeout) Erika Mustermann from fe80::1",
                "Timeout (timeout) [USER] from ",
                id="ipv6-without-a-browser",
            ),
            pytest.param(
                "Refusing to allow Erika Mustermann to subscribe to event probe",
                "Refusing to allow [USER] to subscribe to event probe",
                id="refused",
            ),
        ],
    )
    async def test_the_user_core_names_in_the_log_is_redacted(
        self,
        write_error_log: Callable[[str], None],
        core_client: HomeAssistantClient,
        logged: str,
        reported: str,
    ) -> None:
        """Core names the user of a WebSocket command it fails or refuses; the
        report is public."""
        write_error_log(f"2026-12-12 ERROR (MainThread) [core] {logged}\n")

        log = (await report_issue(core_client))["core_error_log"]

        assert "Mustermann" not in log
        assert reported in log


class TestComponentLog:
    async def test_the_component_and_its_server_get_their_own_section(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A busy home-assistant.log pushes the component's lines out of the
        Home Assistant Error Log window. Core keeps them apart, also what it
        logs about the component under a logger of its own."""
        await set_up_core_logs(hass)
        # The in-process server runs with FASTMCP_LOG_ENABLED off, so FastMCP's
        # loggers reach Core's log; this process imported it with its own handler.
        monkeypatch.setattr(logging.getLogger("fastmcp"), "propagate", True)
        for name, line in (
            ("custom_components.ha_mcp_tools", "COMPONENT_LINE"),
            ("fastmcp.custom_components.ha_mcp_tools.server", "SERVER_LINE"),
            ("homeassistant.setup", "Setup failed for 'ha_mcp_tools'"),
            ("homeassistant.components.other", "OTHER_LINE"),
        ):
            logging.getLogger(name).error(line)

        report = await report_issue(core_client)

        log = report["component_log"]
        assert "COMPONENT_LINE" in log
        assert "SERVER_LINE" in log
        assert "Setup failed for 'ha_mcp_tools'" in log
        assert "OTHER_LINE" not in log
        for surface in ("formatted_report", "issue_body"):
            assert log in report[surface].split("HA-MCP Component Log", 1)[1]

    async def test_debug_logging_does_not_push_the_error_out(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Debug logging is what a reporter is asked to switch on."""
        await set_up_core_logs(hass)
        component = logging.getLogger("custom_components.ha_mcp_tools")
        caplog.set_level(logging.DEBUG, logger=component.name)
        component.error("THE_ERROR")
        for number in range(1_000):
            component.debug("frame %d %s", number, "x" * 100)

        assert "THE_ERROR" in (await report_issue(core_client))["component_log"]

    async def test_a_long_component_log_keeps_its_newest_entries(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_core_logs(hass)
        # One logger each: Core folds repeats of one line into one entry.
        for number in range(40):
            logging.getLogger(f"custom_components.ha_mcp_tools.n{number}").error(
                "ENTRY_%02d %s", number, "x" * 200
            )

        log = (await report_issue(core_client))["component_log"]

        assert "truncated" in log
        assert "ENTRY_00" not in log
        assert "ENTRY_38" in log
        assert log.index("ENTRY_38") < log.index("ENTRY_39")

    async def test_the_debug_switch_reaches_the_servers_fastmcp_loggers(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        """FastMCP puts its own prefix before the package name, so only the
        manifest tells Core that the in-process server's tool errors and
        invalid arguments belong to the integration."""
        await set_up_core_logs(hass)
        # The name FastMCP gives a logger of the server imported below the component.
        server = get_logger("custom_components.ha_mcp_tools._bundled.ha_mcp.server")
        levels = []

        # NOTSET switches it off again: the level is the process's, not this hass's.
        for level in ("DEBUG", "NOTSET"):
            reply = await core_client.send_websocket_message(
                {
                    "type": "logger/integration_log_level",
                    "integration": "ha_mcp_tools",
                    "level": level,
                    "persistence": "none",
                }
            )
            assert reply["success"], reply
            levels.append(server.getEffectiveLevel())

        assert levels[0] == logging.DEBUG
        assert levels[1] > logging.DEBUG

    async def test_an_entry_keeps_everything_core_sends_for_it(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
    ) -> None:
        """Where it was logged, how often, each wording and the traceback: what
        a maintainer otherwise has to ask for."""
        await set_up_core_logs(hass)
        component = logging.getLogger("custom_components.ha_mcp_tools")
        for attempt in range(3):
            with freeze_time(f"2026-12-12 10:0{attempt}:00+00:00"):
                try:
                    raise ValueError("boom")
                except ValueError:
                    component.exception("Bring-up %d failed", attempt)

        log = (await report_issue(core_client))["component_log"]

        reply = await core_client.send_websocket_message({"type": "system_log/list"})
        [entry] = [e for e in reply["result"] if e["name"] == component.name]
        assert entry["count"] == 3
        for fact in (
            f"name={component.name}",
            "level=ERROR",
            entry["source"][0],
            "timestamp=2026-12-12 10:02:00Z",
            "count=3",
            "first_occurred=2026-12-12 10:00:00Z",
            "Bring-up 0 failed",
            "Bring-up 1 failed",
            "Bring-up 2 failed",
            entry["exception"].rstrip(),
        ):
            assert fact in log

    async def test_a_field_core_adds_to_an_entry_reaches_the_report(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_core_logs(hass)
        logging.getLogger("custom_components.ha_mcp_tools").error("THE_ERROR")
        core_entry = system_log.LogEntry.to_dict

        def newer_core(entry: system_log.LogEntry) -> dict[str, Any]:
            return {**core_entry(entry), "thread_name": "MainThread"}

        with patch.object(system_log.LogEntry, "to_dict", newer_core):
            log = (await report_issue(core_client))["component_log"]

        assert "thread_name=MainThread" in log

    async def test_a_secret_in_an_entry_is_scrubbed(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_core_logs(hass)
        logging.getLogger("custom_components.ha_mcp_tools").error("token %s", JWT)

        log = (await report_issue(core_client))["component_log"]

        assert "[REDACTED_JWT]" in log
        assert "eyJ" not in log

    async def test_a_quiet_component_gets_no_section(
        self, hass: HomeAssistant, core_client: HomeAssistantClient
    ) -> None:
        await set_up_core_logs(hass)

        report = await report_issue(core_client)

        assert report["component_log"] == ""
        assert "HA-MCP Component Log" not in report["issue_body"]

    async def test_an_unserved_system_log_is_not_a_quiet_component(
        self, core_client: HomeAssistantClient
    ) -> None:
        """Without ``system_log`` Core rejects the read."""
        rejected = await core_client.send_websocket_message({"type": "system_log/list"})

        report = await report_issue(core_client)

        assert rejected["error"] in report["component_log"]
        assert "HA-MCP Component Log" in report["issue_body"]

    async def test_an_unanswered_system_log_is_not_a_quiet_component(
        self,
        hass: HomeAssistant,
        core_client: HomeAssistantClient,
    ) -> None:
        await set_up_core_logs(hass)
        socket = await pooled_socket(core_client)

        with dropped_on(hass, "system_log/list", socket):
            report = await report_issue(core_client)

        assert "did not serve" in report["component_log"]


class TestAddOnLog:
    async def test_add_on_reads_its_own_log_from_the_supervisor(
        self,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The add-on's container log is the one place its own startup
        errors appear; colour codes and addresses come out of it."""
        seen: list[tuple[str, str]] = []

        async def own_logs(request: web.Request) -> web.Response:
            seen.append((request.path, request.headers["Authorization"]))
            return web.Response(
                text="INFO ha_mcp: connected to 127.0.0.1:8123\n"
                "\x1b[31mERROR\x1b[0m: fail\n"
            )

        await serve_supervisor(aiohttp_client, monkeypatch, own_logs)

        report = await report_issue(core_client)

        assert seen == [("/addons/self/logs", "Bearer supervisor-token")]
        log = report["addon_logs"]
        assert "ha_mcp: connected to [IP]" in log
        assert "127.0.0.1" not in log
        assert "\x1b[" not in log
        assert "truncated" not in log
        for surface in ("formatted_report", "issue_body"):
            assert "Add-on Container Logs" in report[surface]
        assert report_line(report, "Installation Method") == "addon"

    async def test_long_log_keeps_its_most_recent_lines(
        self,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await serve_supervisor(
            aiohttp_client,
            monkeypatch,
            _logs("OLDEST_LINE\n" + "x" * 5_000 + "\nTAIL_MARKER"),
        )

        log = (await report_issue(core_client))["addon_logs"]

        assert log.startswith("[...truncated")
        assert log.endswith("TAIL_MARKER")
        assert "OLDEST_LINE" not in log

    async def test_log_is_redacted_before_it_is_cut(
        self,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await serve_supervisor(aiohttp_client, monkeypatch, _logs(MANY_TOKENS))

        log = (await report_issue(core_client))["addon_logs"]

        assert "truncated" not in log
        assert log.count("[REDACTED_JWT]") == 100
        assert "eyJ" not in log

    async def test_refused_log_read_says_so_in_its_section(
        self,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Left out, the section read like an install that is not an app."""

        async def forbidden(request: web.Request) -> web.Response:
            return web.Response(status=403, text="Forbidden")

        await serve_supervisor(aiohttp_client, monkeypatch, forbidden)

        report = await report_issue(core_client)

        assert "HTTP 403" in report["addon_logs"]
        assert report["addon_logs"] in report["issue_body"]

    async def test_unreachable_supervisor_says_so_in_the_section(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SUPERVISOR_TOKEN", "supervisor-token")
        monkeypatch.setenv("SUPERVISOR_BASE_URL", refused_url())

        report = await report_issue(core_client)

        assert report["success"] is True
        assert "Supervisor did not serve" in report["addon_logs"]

    async def test_a_silent_supervisor_is_named_by_the_error_it_caused(
        self,
        core_client: HomeAssistantClient,
        aiohttp_client: Any,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A timeout carries no text of its own."""
        release = asyncio.Event()

        async def silent(request: web.Request) -> web.Response:
            await release.wait()
            return web.Response()

        await serve_supervisor(aiohttp_client, monkeypatch, silent)
        monkeypatch.setattr(
            bug_report_sources,
            "make_supervisor_httpx_client",
            lambda **options: make_supervisor_httpx_client(
                **{**options, "timeout": 0.2}
            ),
        )
        try:
            log = (await report_issue(core_client))["addon_logs"]
        finally:
            release.set()

        assert "ReadTimeout" in log

    async def test_empty_supervisor_token_is_not_an_add_on(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SUPERVISOR_TOKEN", "")

        report = await report_issue(core_client)

        assert report_line(report, "Installation Method") != "addon"
        assert report["addon_logs"] == ""
        assert "Add-on Container Logs" not in report["formatted_report"]


class TestServerLogs:
    async def test_startup_log_loses_the_connect_url_secret(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """GHSA-mc92-ww4q-6fg4: the startup log names the connect URL, whose
        secret path must not reach a pasted public report. Only the report's
        copy is scrubbed; the collected record stays as logged."""
        collector = record_startup_log(
            monkeypatch,
            f"Starting MCP server 'ha-mcp' on http://127.0.0.1:9583{SECRET_PATH}",
        )

        report = await report_issue(core_client)

        for text in (
            report["startup_logs"][0]["message"],
            report["formatted_report"],
            report["issue_body"],
        ):
            assert SECRET_PATH not in text
            assert "[REDACTED_SECRET_PATH]" in text
        assert SECRET_PATH in collector.get_logs()[0]["message"]

    async def test_recent_tool_calls_are_listed_newest_first_within_the_bound(
        self, core_client: HomeAssistantClient
    ) -> None:
        """``tool_call_count`` sizes the log to the calls since the issue
        started, so older calls stay out and the failing one is in."""
        for _ in range(20):
            log_tool_call("ha_search", {}, execution_time_ms=5, success=True)
        log_tool_call("ha_get_state", {}, execution_time_ms=5, success=True)
        log_tool_call(
            "ha_call_service",
            {},
            execution_time_ms=5,
            success=False,
            error_message="Entity not found",
        )

        report = await report_issue(core_client, tool_call_count=1)

        count = report["log_count"]
        assert 2 <= count < 22
        assert [log["tool_name"] for log in report["recent_logs"][:2]] == [
            "ha_call_service",
            "ha_get_state",
        ]
        formatted = report["formatted_report"]
        assert f"=== Recent Tool Calls ({count} entries) ===" in formatted
        assert "| ha_get_state | OK |" in formatted
        assert "| ha_call_service | FAIL |" in formatted
        assert "## 📊 Recent Tool Calls" in report["issue_body"]

    async def test_call_and_startup_lines_are_redacted_before_they_are_cut(
        self, core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each line of the summaries is cut short; three tokens are longer
        than either cut as written and shorter once redacted."""
        tokens = f"{JWT} {JWT} {JWT}"
        log_tool_call(
            "ha_call_service",
            {},
            execution_time_ms=5,
            success=False,
            error_message=tokens,
        )
        record_startup_log(monkeypatch, tokens)

        formatted = (await report_issue(core_client))["formatted_report"]

        redacted = "[REDACTED_JWT] [REDACTED_JWT] [REDACTED_JWT]"
        assert f"Error: {redacted}" in formatted
        assert f"FastMCP: {redacted}" in formatted
        assert "eyJ" not in formatted


class TestSecretPathRedaction:
    """The connect and settings URLs carry a secret path the report must not
    hand to an MCP client or a public issue."""

    def test_generated_secret_path_is_redacted(self) -> None:
        out = sanitize_log_text(f"on http://127.0.0.1:9583{SECRET_PATH}/mcp")
        assert SECRET_PATH not in out
        assert "[REDACTED_SECRET_PATH]" in out

    def test_configured_secret_path_is_redacted(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A custom path has no ``/private_`` shape to fall back on."""
        monkeypatch.setenv("MCP_SECRET_PATH", "/customhook")
        out = sanitize_log_text("connect at http://ha.local:9583/customhook/mcp")
        assert "/customhook" not in out
        assert "[REDACTED_SECRET_PATH]" in out

    @pytest.mark.parametrize("configured", ["/admin_ui", "/admin_ui "])
    def test_configured_settings_path_is_redacted(
        self, monkeypatch: pytest.MonkeyPatch, configured: str
    ) -> None:
        """GHSA-mx64-982r-65vg. The settings UI mounts at the stripped value,
        so a value with stray whitespace must be redacted stripped too."""
        monkeypatch.delenv("MCP_SECRET_PATH", raising=False)
        monkeypatch.setenv("MCP_SETTINGS_SECRET_PATH", configured)
        out = sanitize_log_text(
            "Settings UI available at: http://ha.local:8086/admin_ui/settings"
        )
        assert "/admin_ui" not in out
        assert "[REDACTED_SECRET_PATH]" in out

    def test_default_mcp_path_is_kept(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The low-entropy ``/mcp`` default is no secret; redacting it is noise."""
        monkeypatch.delenv("MCP_SECRET_PATH", raising=False)
        assert "/mcp" in sanitize_log_text("on http://127.0.0.1:9583/mcp")

    def test_short_configured_path_redacts_only_its_own_segment(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("MCP_SECRET_PATH", "/ha")
        out = sanitize_log_text("Connecting to /happy/path via /ha")
        assert "/happy/path" in out
        assert out.count("[REDACTED_SECRET_PATH]") == 1
