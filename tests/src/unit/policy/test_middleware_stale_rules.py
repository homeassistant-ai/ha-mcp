"""A require-approval rule on an argument the tool no longer takes.

Such a rule can never match again; the gate holds every call of the tool
instead (fail closed) and names the rule, so the operator learns it needs
rewriting. Real FastMCP and PolicyMiddleware; the tool is a recorder.
"""

from __future__ import annotations

from typing import Any

import pytest

from ha_mcp._vendor.fastmcp import Client, FastMCP
from ha_mcp._vendor.mcp.types import TextContent
from ha_mcp.policy.approval_queue import ApprovalQueue
from ha_mcp.policy.model import Policy, Predicate, Rule

from ._middleware_core import gate

CALL = {"radio": "zwave", "command": "zwave_js/network_status"}


def radio_server(*rules: Rule) -> tuple[FastMCP, list[dict[str, Any]]]:
    server = FastMCP("stale-rule-test")
    ran: list[dict[str, Any]] = []

    @server.tool(name="ha_manage_radio", annotations={"readOnlyHint": False})
    async def manage(radio: str, command: str | None = None) -> dict[str, bool]:
        ran.append({"radio": radio, "command": command})
        return {"ran": True}

    @server.tool(name="ha_get_state", annotations={"readOnlyHint": False})
    async def state(entity_id: str) -> dict[str, bool]:
        return {"ran": True}

    server.add_middleware(gate(Policy(rules=list(rules)), ApprovalQueue()))
    return server, ran


async def _call(server: FastMCP) -> tuple[bool, str]:
    async with Client(server) as client:
        result = await client.call_tool("ha_manage_radio", CALL, raise_on_error=False)
    content = result.content[0]
    assert isinstance(content, TextContent)
    return result.is_error, content.text


async def test_a_rule_on_a_retired_argument_holds_every_call() -> None:
    rule = Rule(
        tool_name="ha_manage_radio",
        when=[Predicate(path="args.action", op="eq", value="hard_reset")],
    )
    server, ran = radio_server(rule)

    is_error, text = await _call(server)

    assert is_error
    assert '"USER_APPROVAL_REQUIRED"' in text
    assert "args.action" in text
    assert ran == []


@pytest.mark.parametrize(
    "path",
    ["args.command", "args.*", "args.*~", "args"],
    ids=["declared", "wildcard", "keys", "bare"],
)
async def test_a_rule_that_names_no_retired_argument_gates_only_its_match(
    path: str,
) -> None:
    """The control: a rule on a declared argument, or on none in particular,
    still gates only the calls it matches."""
    rule = Rule(
        tool_name="ha_manage_radio",
        when=[Predicate(path=path, op="eq", value="zwave_js/hard_reset_controller")],
    )
    server, ran = radio_server(rule)

    is_error, _ = await _call(server)

    assert not is_error
    assert ran == [CALL]


async def test_a_retired_argument_of_another_tool_gates_only_that_tool() -> None:
    """ha_manage_radio declares no entity_id; the rule is ha_get_state's. A
    rule of its own that does not match makes the gate read its arguments."""
    server, ran = radio_server(
        Rule(
            tool_name="ha_get_state",
            when=[Predicate(path="args.entity_id", op="eq", value="light.hall")],
        ),
        Rule(
            tool_name="ha_manage_radio",
            when=[
                Predicate(
                    path="args.command", op="eq", value="zwave_js/hard_reset_controller"
                )
            ],
        ),
    )

    is_error, _ = await _call(server)

    assert not is_error
    assert ran == [CALL]
