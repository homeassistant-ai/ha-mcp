"""The raw escape hatches never reach the ``ha_mcp_tools`` component.

The component's own ``ha_mcp_tools/*`` commands are registered on Core, so a
refused command would reach the real handler (``dashboard_edit`` skips the
dashboard tool's backup and policy boundary, ``server_entry_update`` installs
any pip requirement as the server); a spy on the client proves a refused call
is never sent.
"""

from typing import Any
from unittest.mock import patch

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.device_control import DeviceControlTools
from ha_mcp.tools.tools_service import ServiceTools

from ._client_spies import sent_messages
from ._code_mode import run_custom_tool


@pytest.mark.parametrize(
    "command", ["ha_mcp_tools/dashboard_edit", "HA_MCP_TOOLS/DASHBOARD_EDIT"]
)
async def test_native_edit_cannot_bypass_dashboard_tool(
    component_core_client: HomeAssistantClient, command: str
) -> None:
    tools = ServiceTools(
        component_core_client, DeviceControlTools(client=component_core_client)
    )
    with (
        sent_messages(component_core_client) as sent,
        pytest.raises(ToolError, match="Use the dedicated ha-mcp tools instead"),
    ):
        await tools.ha_call_service(ws_command=command)
    sent.assert_not_awaited()


@pytest.mark.parametrize(
    "message",
    [
        {"type": "ha_mcp_tools/dashboard_edit", "config": {"views": []}},
        {"type": "ha_mcp_tools/server_entry_update", "pip_spec": "other-package"},
        {
            "type": "call_service",
            "domain": "HA_MCP_TOOLS",
            "service": "get_caller_token",
            "return_response": True,
        },
    ],
    ids=["component-command", "server-install", "service-call"],
)
async def test_sandbox_ws_send_cannot_reach_the_component(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
) -> None:
    """Code Mode cannot fetch the caller token or replace the server."""
    with sent_messages(component_core_client) as sent:
        result = await run_custom_tool(
            component_core_client, monkeypatch, f"await ws_send({message!r})"
        )
    assert "blocked from the sandbox" in result.get("error", "")
    sent.assert_not_awaited()


@pytest.mark.parametrize(
    "endpoint",
    [
        "/api/services/ha_mcp_tools/get_caller_token?return_response",
        "services/%68a_mcp_tools/set_allowed_paths",
    ],
    ids=["plain", "percent-encoded"],
)
async def test_sandbox_api_post_cannot_call_component_services(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    """Code Mode cannot fetch the caller token or widen the file paths over REST."""
    with patch.object(
        component_core_client,
        "guarded_request",
        wraps=component_core_client.guarded_request,
    ) as sent:
        result = await run_custom_tool(
            component_core_client, monkeypatch, f"await api_post({endpoint!r}, {{}})"
        )
    assert "blocked from the sandbox" in result.get("error", "")
    sent.assert_not_awaited()
