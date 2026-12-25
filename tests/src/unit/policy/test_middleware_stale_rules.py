"""A require-approval rule on an argument the tool no longer takes.

Such a rule can never match again; the gate holds every call of the tool
that no other rule matches instead (fail closed), with no remember window,
and names the rule, so the operator learns it needs rewriting. Real FastMCP
and PolicyMiddleware; the tool is a recorder.
"""

from __future__ import annotations

from typing import Any

import anyio
import pytest

from ha_mcp._vendor.fastmcp import Client, FastMCP
from ha_mcp._vendor.mcp.types import TextContent
from ha_mcp.policy.approval_queue import ApprovalQueue, compute_args_hash
from ha_mcp.policy.model import Policy, Predicate, Rule

from ._middleware_core import QueueWatch, gate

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
    assert "no longer takes the argument 'action'" in text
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


STALE = Rule(
    tool_name="ha_manage_radio",
    when=[Predicate(path="args.action", op="eq", value="hard_reset")],
    remember_minutes=60,
)


def _match(remember_minutes: int) -> Rule:
    return Rule(
        tool_name="ha_manage_radio",
        when=[Predicate(path="args.command", op="eq", value=CALL["command"])],
        remember_minutes=remember_minutes,
    )


async def _remembered_after_one_approval(
    rules: list[Rule], monkeypatch: pytest.MonkeyPatch
) -> bool:
    server = FastMCP("stale-rule-window-test")

    @server.tool(name="ha_manage_radio", annotations={"readOnlyHint": False})
    async def manage(radio: str, command: str | None = None) -> dict[str, bool]:
        return {"ran": True}

    queue = ApprovalQueue()
    watch = QueueWatch(queue, monkeypatch)
    server.add_middleware(gate(Policy(rules=rules), queue, wait_seconds=5))

    async def approve() -> None:
        (entry,) = await watch.until(1)
        queue.approve(entry.token)

    async with Client(server) as client, anyio.create_task_group() as tg:
        tg.start_soon(approve)
        result = await client.call_tool("ha_manage_radio", CALL, raise_on_error=False)
    assert not result.is_error, result
    return queue.is_remembered("ha_manage_radio", compute_args_hash(CALL))


@pytest.mark.parametrize(
    ("rules", "remembered"),
    [([STALE], False), ([STALE, _match(0)], False), ([STALE, _match(60)], True)],
    ids=["stale-only", "stale-before-single-use-match", "stale-before-match"],
)
async def test_the_matching_rule_not_a_stale_one_sets_the_window(
    rules: list[Rule], remembered: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale rule's window was set for the calls it used to match; after one
    approval only a matching rule's window lets an identical call through."""
    assert await _remembered_after_one_approval(rules, monkeypatch) is remembered


async def test_a_rule_on_the_entity_an_assist_call_names_is_not_stale() -> None:
    """ha_call_assist declares no entity_id: the gate reads it from ``data``."""
    server = FastMCP("assist-rule-test")
    ran: list[dict[str, Any] | None] = []

    @server.tool(name="ha_call_assist", annotations={"readOnlyHint": False})
    async def call(
        tool: str | None = None, data: dict[str, Any] | None = None
    ) -> dict[str, bool]:
        ran.append(data)
        return {"ran": True}

    rule = Rule(
        tool_name="ha_call_assist",
        when=[Predicate(path="args.entity_id", op="eq", value="lock.front")],
    )
    server.add_middleware(gate(Policy(rules=[rule]), ApprovalQueue()))
    light = {"name": "light.hall"}

    async with Client(server) as client:
        for arguments in (
            {"tool": "intent__HassTurnOff", "data": {"name": "lock.front"}},
            {"tool": "intent__HassTurnOff", "data": {"area": "Hall"}},
            {"tool": "intent__HassTurnOff", "data": light},
            {},
        ):
            await client.call_tool("ha_call_assist", arguments, raise_on_error=False)

    assert ran == [light, None]
