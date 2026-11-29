"""Manual Local stdio diagnostics."""

from __future__ import annotations

from typing import Any

from ha_mcp._vendor.mcp.types import Implementation
from ha_mcp.client.rest_client import HomeAssistantClient
from tests.src.unit._report_issue import report_issue, report_line
from tests.src.unit.test_bug_report_templates import connection as connection


class TestClientHost:
    @staticmethod
    async def _host(client: HomeAssistantClient, client_info: Implementation) -> str:
        report = await report_issue(client, client_info=client_info)
        return report_line(report, "MCP Client Host")

    async def test_stdio_host_detected_renders_name_and_version(
        self, core_client: HomeAssistantClient, connection: Any
    ) -> None:
        connection("stdio", {"name": "Claude Desktop", "version": "2.110.0"})
        line = await self._host(
            core_client,
            Implementation(name="local-agent-mode-Home Assistant", version="1.0"),
        )
        assert line == (
            "Claude Desktop (local agent mode); "
            "Claude Desktop 2.110.0 _(from the parent process)_"
        )

    async def test_stdio_without_host_says_not_detected(
        self, core_client: HomeAssistantClient, connection: Any
    ) -> None:
        connection("stdio")
        line = await self._host(
            core_client, Implementation(name="cursor-vscode", version="1.0")
        )
        assert line == "not detected"
