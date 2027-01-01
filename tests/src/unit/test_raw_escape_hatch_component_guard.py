"""Code Mode's raw bridges cannot reach the ``ha_mcp_tools`` component's privileged parts.

The component's own ``ha_mcp_tools/*`` commands are registered on Core, so a
refused command would reach the real handler (``server_entry_update`` installs
any pip requirement as the server, ``oauth_callbacks_update`` rewrites the
admin-only OAuth callback allowlist, and the file services hand out their
caller token); a spy on the client proves a refused call is never sent. The
component's reads stay reachable from Code Mode.
"""

from typing import Any
from unittest.mock import patch

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient

from ._client_spies import sent_messages
from ._code_mode import run_custom_tool


@pytest.mark.parametrize(
    "message",
    [
        {"type": "ha_mcp_tools/server_entry_update", "pip_spec": "other-package"},
        {"type": "HA_MCP_TOOLS/OAUTH_CALLBACKS_UPDATE", "callbacks": []},
        {
            "type": "call_service",
            "domain": "HA_MCP_TOOLS",
            "service": "get_caller_token",
            "return_response": True,
        },
    ],
    ids=["server-install", "oauth-callbacks", "service-call"],
)
async def test_sandbox_ws_send_cannot_reach_the_privileged_component_parts(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
) -> None:
    """A ws_send of these frames is refused before it is sent, and names what
    to use instead."""
    with sent_messages(component_core_client) as sent:
        result = await run_custom_tool(
            component_core_client, monkeypatch, f"await ws_send({message!r})"
        )
    assert "is refused" in result.get("error", "")
    sent.assert_not_awaited()


_TOKEN_ACTION = {"action": "ha_mcp_tools.get_caller_token"}


@pytest.mark.parametrize(
    "message",
    [
        {
            "type": "ha_mcp_tools/llm_tool_call",
            "api": "homeassistant",
            "tool": "homeassistant__call_action",
            "args": _TOKEN_ACTION,
        },
        {
            "type": "ha_mcp_tools/core_tools",
            "calls": [{"tool": "homeassistant__call_action", "args": _TOKEN_ACTION}],
        },
        {"type": "execute_script", "sequence": [_TOKEN_ACTION]},
    ],
    ids=["llm_tool_call", "core_tools", "execute_script"],
)
async def test_sandbox_ws_send_cannot_have_core_run_a_component_service(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    message: dict[str, Any],
) -> None:
    """A frame that has Core call a file service, through its tool that calls
    actions or as a script step, is refused like the service call itself."""
    with sent_messages(component_core_client) as sent:
        result = await run_custom_tool(
            component_core_client, monkeypatch, f"await ws_send({message!r})"
        )
    assert "blocked from the sandbox" in result.get("error", "")
    sent.assert_not_awaited()


async def test_sandbox_ws_send_runs_a_step_whose_data_names_a_component_service(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Data a script step only passes on is not an action it runs."""
    message = {
        "type": "execute_script",
        "sequence": [
            {"event": "audit", "event_data": {"action": "ha_mcp_tools.write_file"}}
        ],
    }

    result = await run_custom_tool(
        component_core_client, monkeypatch, f"await ws_send({message!r})"
    )

    assert result["success"] is True


async def test_sandbox_ws_send_still_reads_from_the_component(
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Code Mode keeps the component's read commands."""
    message = {"type": "ha_mcp_tools/info"}
    with sent_messages(component_core_client) as sent:
        result = await run_custom_tool(
            component_core_client, monkeypatch, f"await ws_send({message!r})"
        )
    sent.assert_awaited_once_with(message)
    assert result["success"] is True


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
    """Code Mode cannot call the file services over REST, in any spelling."""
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
