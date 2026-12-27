"""A call made from an outdated tool list makes the client fetch the list again.

A client keeps the tool list it fetched before an ha-mcp update. Without the
notice, an open session goes on offering tools and parameters that are gone
until its user reconnects it.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import Mock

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
    server: HomeAssistantSmartMCPServer,
    tool: str,
    arguments: dict[str, Any],
    protocol: str = "2026-07-28",
) -> int:
    refreshes = _Refreshes()
    mode = "auto" if protocol == "2026-07-28" else "legacy"
    async with Client(server.mcp, message_handler=refreshes, mode=mode) as client:
        assert client.protocol_version == protocol
        await client.call_tool(tool, arguments, raise_on_error=False)
    return refreshes.count


@pytest.mark.parametrize(
    ("setting", "tool", "arguments"),
    [
        pytest.param(None, "ha_removed_in_an_update", {}, id="removed tool"),
        pytest.param(None, "ha_get_addon", {}, id="renamed tool"),
        pytest.param(
            None,
            "ha_get_entity_exposure",
            {"entity_id": "sun.sun", "assistant": "conversation"},
            id="renamed tool whose arguments cannot be adapted",
        ),
        pytest.param(
            None,
            "ha_config_get_automation",
            {"identifier": "automation.morning"},
            id="renamed parameter",
        ),
        pytest.param(
            None, "ha_get_skill_guide", {"removed": 1}, id="removed parameter"
        ),
        pytest.param(
            "ENABLE_TOOL_SEARCH",
            "ha_call_read_tool",
            {"name": "ha_get_addon", "arguments": {}},
            id="renamed tool through tool search",
        ),
        pytest.param(
            "READ_ONLY_MODE",
            "ha_config_set_scene",
            {"scene_id": "x", "config": {}},
            id="tool hidden by Read Only Mode",
        ),
        pytest.param(
            "READ_ONLY_MODE",
            "ha_call_write_tool",
            {"name": "ha_config_set_scene", "arguments": {}},
            id="write proxy hidden by Read Only Mode",
        ),
        pytest.param(
            "READ_ONLY_MODE",
            "ha_call_delete_tool",
            {"name": "ha_manage_backup", "arguments": {"action": "delete"}},
            id="delete proxy to a tool Read Only Mode allows in part",
        ),
    ],
)
async def test_an_outdated_call_refreshes_the_clients_tools(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    setting: str | None,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    if setting:
        monkeypatch.setenv(setting, "true")
    assert await _refreshes_after(request.getfixturevalue("server"), tool, arguments)


@pytest.mark.parametrize(
    "arguments",
    [
        pytest.param({}, id="valid call"),
        pytest.param({"file": {"wrong": "type"}}, id="wrong type"),
    ],
)
async def test_a_current_call_does_not_make_the_client_fetch_the_list_again(
    server: HomeAssistantSmartMCPServer, arguments: dict[str, Any]
) -> None:
    assert not await _refreshes_after(server, "ha_get_skill_guide", arguments)


async def test_an_older_protocol_client_is_not_sent_the_notice(
    server: HomeAssistantSmartMCPServer,
) -> None:
    assert not await _refreshes_after(
        server, "ha_removed_in_an_update", {}, protocol="2025-11-25"
    )


async def test_a_notice_that_cannot_be_sent_leaves_the_answer_alone(
    server: HomeAssistantSmartMCPServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "ha_mcp.mcp_client_context.ToolListChangedNotification",
        Mock(side_effect=RuntimeError("no way to the client")),
    )
    async with Client(server.mcp) as client:
        result = await client.call_tool(
            "ha_removed_in_an_update", {}, raise_on_error=False
        )
    assert "ha_removed_in_an_update" in result.content[0].text
