"""Code Mode refuses a blocked tool named with the instance prefix."""

from __future__ import annotations

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import reset_global_settings

from ._code_mode import run_custom_tool


async def test_a_prefixed_blocked_tool_cannot_be_called_from_sandbox_code(
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without canonicalization, ``ha7_manage_custom_tool`` misses the block list."""
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    reset_global_settings()
    result = await run_custom_tool(
        core_client,
        monkeypatch,
        'await call_tool("ha7_manage_custom_tool", {"list_saved": True})',
    )
    assert "cannot be called from sandbox code" in result["error"]["message"]
    assert "ha_manage_custom_tool" in result["error"]["message"]
