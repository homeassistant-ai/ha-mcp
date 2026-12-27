"""A call made from an outdated tool list makes the client fetch the list again.

A client keeps the tool list it fetched before an ha-mcp update. Without the
notice, an open session goes on offering tools and parameters that are gone
until its user reconnects it.
"""

from __future__ import annotations

from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client
from ha_mcp._vendor.fastmcp.client.messages import MessageHandler
from ha_mcp._vendor.mcp_types import ToolListChangedNotification
from ha_mcp.server import HomeAssistantSmartMCPServer


class _Refreshes(MessageHandler):
    """Counts how often the server told the client to fetch its tools again."""

    count = 0

    async def on_tool_list_changed(
        self, notification: ToolListChangedNotification
    ) -> None:
        self.count += 1


async def _refreshes_after(
    server: HomeAssistantSmartMCPServer, tool: str, arguments: dict[str, Any]
) -> int:
    refreshes = _Refreshes()
    async with Client(server.mcp, message_handler=refreshes) as client:
        assert client.protocol_version == "2026-07-28"
        await client.call_tool(tool, arguments, raise_on_error=False)
    return refreshes.count


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        pytest.param("ha_removed_in_an_update", {}, id="removed tool"),
        pytest.param("ha_get_addon", {}, id="renamed tool"),
        pytest.param("ha_get_skill_guide", {"removed": 1}, id="removed parameter"),
    ],
)
async def test_an_outdated_call_refreshes_the_clients_tools(
    server: HomeAssistantSmartMCPServer, tool: str, arguments: dict[str, Any]
) -> None:
    assert await _refreshes_after(server, tool, arguments) > 0


async def test_a_current_call_does_not_make_the_client_fetch_the_list_again(
    server: HomeAssistantSmartMCPServer,
) -> None:
    assert await _refreshes_after(server, "ha_get_skill_guide", {}) == 0
