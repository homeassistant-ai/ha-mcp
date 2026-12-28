"""Policy rules authored with an advertised instance-prefixed tool name."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.config import reset_global_settings
from ha_mcp.policy.approval_queue import ApprovalQueue
from ha_mcp.policy.model import Rule
from ha_mcp.policy.persistence import POLICY_FILENAME, load_policy
from ha_mcp.tools.tools_security_policy import SecurityPolicyTools
from ha_mcp.utils.data_paths import get_data_dir

from ._middleware_core import error_body, gate, tool_call

_CALL = {
    "domain": "light",
    "service": "turn_on",
    "entity_id": "light.kitchen",
}


@pytest.fixture(autouse=True)
def _instance_seven(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("HAMCP_INSTANCE_IDENTIFIER", "7")
    reset_global_settings()
    yield
    reset_global_settings()


async def test_saving_a_prefixed_rule_stores_the_canonical_tool_name() -> None:
    tools = SecurityPolicyTools(MagicMock(), None)

    await tools.ha_manage_security_policy(
        action="set",
        policy={
            "wait_seconds": 5,
            "approval_ttl_minutes": 5,
            "rules": [{"tool_name": "ha7_call_service"}],
            "version": 0,
        },
    )
    got = await tools.ha_manage_security_policy(action="get")

    assert got["data"]["policy"]["rules"][0]["tool_name"] == "ha_call_service"
    stored = json.loads((get_data_dir() / POLICY_FILENAME).read_text())
    assert stored["rules"][0]["tool_name"] == "ha_call_service"


async def test_a_prefixed_saved_rule_gates_prefixed_and_canonical_calls() -> None:
    tools = SecurityPolicyTools(MagicMock(), None)
    await tools.ha_manage_security_policy(
        action="set",
        policy={
            "wait_seconds": 5,
            "approval_ttl_minutes": 5,
            "rules": [{"tool_name": "ha7_call_service"}],
            "version": 0,
        },
    )
    policy = load_policy(get_data_dir())
    mw = gate(policy, ApprovalQueue())

    for name in ("ha7_call_service", "ha_call_service"):
        call_next = AsyncMock()
        with pytest.raises(ToolError) as ei:
            await mw.on_call_tool(tool_call(name, _CALL), call_next)
        assert error_body(ei.value)["error"]["code"] == "USER_APPROVAL_REQUIRED"
        call_next.assert_not_called()


def test_a_non_ascii_digit_rule_name_is_not_canonicalized() -> None:
    name = "ha\u0667_call_service"
    assert Rule(tool_name=name).tool_name == name


def test_load_policy_canonicalizes_a_prefixed_stored_rule(tmp_path: Path) -> None:
    (tmp_path / POLICY_FILENAME).write_text(
        json.dumps(
            {
                "wait_seconds": 5,
                "approval_ttl_minutes": 5,
                "rules": [{"tool_name": "ha7_call_service"}],
                "version": 1,
            }
        )
    )

    policy = load_policy(tmp_path)

    assert policy.rules[0].tool_name == "ha_call_service"
