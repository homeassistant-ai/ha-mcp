"""Manual Local stdio diagnostics."""

from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import tools_bug_report
from tests.src.unit._report_issue import report_issue, report_line
from tests.src.unit._tools_addons_core import core_supervisor as core_supervisor
from tests.src.unit._tools_addons_core import supervisor as supervisor
from tests.src.unit._tools_addons_core import target_app as target_app


async def test_stdio_report_detects_its_parent_process(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a stdio server has its host app as the parent process: walking
    the tree over HTTP would name an unrelated process."""
    for name in ("FASTMCP_TRANSPORT", "MCP_HTTP_PORT", "FASTMCP_PORT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys, "argv", ["/usr/bin/ha-mcp"])
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: False))
    walks: list[None] = []

    def walk() -> dict[str, str]:
        walks.append(None)
        return {}

    monkeypatch.setattr(tools_bug_report, "detect_client_host", walk)

    report = await report_issue(core_client)

    assert report_line(report, "MCP Transport") == "stdio"
    assert walks
