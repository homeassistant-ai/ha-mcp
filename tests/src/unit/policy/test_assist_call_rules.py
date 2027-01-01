"""Rules written for one entity judge every way ``ha_call_assist`` reaches one.

Assist matches friendly names, areas and floors, so a call can act on an
entity its arguments do not name. A gate must hold for those calls, and an
approval may cover only what it could see.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from ha_mcp._vendor.fastmcp import Client, FastMCP
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.policy.approval_queue import ApprovalQueue
from ha_mcp.policy.evaluator import evaluate, has_unseen_targets
from ha_mcp.policy.model import Policy, Predicate, Rule

from .._switched_states import set_up_assist
from ._middleware_core import gate

TOOL = "ha_call_assist"
LOCK = "lock.front"
ON_THE_LOCK = Predicate(path="args.data.name", op="eq", value=LOCK)


def _allows(
    args: dict[str, Any], effect: str, rule_tool: str, *when: Predicate
) -> bool:
    rule = {"tool_name": rule_tool, "when": [p.model_dump(mode="json") for p in when]}
    policy = Policy.model_validate({"rule_effect": effect, "rules": [rule]})
    return bool(evaluate(TOOL, args, policy) == "allow")


def _gated(args: dict[str, Any], *when: Predicate, tool: str = TOOL) -> bool:
    return not _allows(args, "require_approval", tool, *when)


def _approved(args: dict[str, Any], *when: Predicate) -> bool:
    return _allows(args, "allow", TOOL, *when)


def _unlock(**data: Any) -> dict[str, Any]:
    return {"tool": "intent__HassTurnOff", "data": data}


UNNAMED = [
    pytest.param(_unlock(name="Front door"), id="friendly-name"),
    pytest.param(_unlock(name="Lock.Front"), id="name-in-capitals"),
    pytest.param(_unlock(name="all"), id="all"),
    pytest.param(_unlock(area="Hall"), id="area"),
    pytest.param(_unlock(floor="Ground"), id="floor"),
    pytest.param(_unlock(domain=["lock"]), id="domain"),
    pytest.param(_unlock(name="lock__front.a"), id="no-entity-id-to-core"),
    pytest.param(_unlock(name=f"{LOCK}\n"), id="line-break-after-an-id"),
    pytest.param({"tool": "intent__HassTurnOff", "data": [LOCK]}, id="not-an-object"),
    pytest.param({"tool": "vacuum__HassVacuumStart"}, id="no-data"),
    pytest.param({"tool": "vacuum__HassVacuumStart", "data": None}, id="null-data"),
]


def test_a_named_entity_is_judged_by_its_id() -> None:
    assert _gated(_unlock(name=LOCK), ON_THE_LOCK)
    assert _approved(_unlock(name=LOCK), ON_THE_LOCK)
    assert not _gated(_unlock(name="light.hall"), ON_THE_LOCK)
    assert not has_unseen_targets(TOOL, _unlock(name=LOCK))


@pytest.mark.parametrize("args", UNNAMED)
def test_an_entity_reached_without_its_id_is_gated_and_never_approved(
    args: dict[str, Any],
) -> None:
    assert _gated(args, ON_THE_LOCK)
    assert not _approved(args, ON_THE_LOCK)
    # An approval of one such call must not cover the next.
    assert has_unseen_targets(TOOL, args)


@pytest.mark.parametrize("args", [_unlock(name=LOCK), _unlock(area="Hall")])
def test_a_rule_for_every_tool_that_names_the_lock_holds_here_too(
    args: dict[str, Any],
) -> None:
    rule = Predicate(path="args.entity_id", op="eq", value=LOCK)
    assert _gated(args, rule, tool="*")


@pytest.mark.parametrize("path", ["args.data", "data"])
def test_a_rule_on_the_whole_data_object_compares_it_as_sent(path: str) -> None:
    whole = Predicate(path=path, op="eq", value={"name": LOCK})
    assert _gated(_unlock(name=LOCK), whole)
    assert _approved(_unlock(name=LOCK), whole)
    assert not _gated(_unlock(name="light.hall"), whole)
    assert not _approved(_unlock(name="light.hall"), whole)
    assert _gated(_unlock(area="Hall"), whole)
    assert not _approved(_unlock(area="Hall"), whole)


def test_other_fields_are_judged_as_sent() -> None:
    hall = Predicate(path="args.data.area", op="eq", value="Hall")
    assert _approved(_unlock(area="Hall"), hall)
    assert not _approved(_unlock(area="Attic"), hall)


def test_an_empty_domain_list_names_no_domain() -> None:
    lock = Predicate(path="args.data.domain", op="eq", value="lock")
    assert _gated(_unlock(area="Hall", domain=[]), lock)


LLM_CALL = {
    "llm_api": "homeassistant",
    "tool": "homeassistant__call_action",
    "data": {"action": "lock.unlock", "name": LOCK},
}


def test_an_llm_api_call_is_never_approved_by_what_it_names() -> None:
    """Its arguments are another tool's: a name there says nothing about what
    it acts on."""
    assert _gated(LLM_CALL, ON_THE_LOCK)
    assert not _approved(LLM_CALL, ON_THE_LOCK)
    describes = {**LLM_CALL, "data": None}
    assert not _gated(describes, ON_THE_LOCK)


def test_an_approval_of_device_control_does_not_cover_the_llm_apis() -> None:
    """Such a rule was written when the tool only controlled exposed devices."""
    this_api = Predicate(path="args.llm_api", op="eq", value="homeassistant")
    assert _approved(_unlock(name=LOCK))
    assert not _approved(LLM_CALL)
    assert not _approved(
        LLM_CALL, Predicate(path="args.tool", op="eq", value=LLM_CALL["tool"])
    )
    assert _approved(LLM_CALL, this_api)
    assert _approved(LLM_CALL, Predicate(path="args", op="eq", value=LLM_CALL))
    # Every call has arguments, so this reads none of them.
    assert not _approved(LLM_CALL, Predicate(path="args", op="exists"))


def test_a_gate_on_the_tool_that_made_these_calls_still_holds_them() -> None:
    former = "ha_manage_pipeline"
    action = Predicate(path="args.command", op="eq", value=LLM_CALL["tool"])
    other = Predicate(path="args.command", op="eq", value="cloud/status")
    as_it_took_them = {
        "llm_api": LLM_CALL["llm_api"],
        "command": LLM_CALL["tool"],
        "data": LLM_CALL["data"],
    }
    whole = Predicate(path="args", op="eq", value=as_it_took_them)
    assert _gated(LLM_CALL, tool=former)
    assert _gated(LLM_CALL, action, tool=former)
    assert _gated(LLM_CALL, whole, tool=former)
    # ``wait`` is ha_call_assist's own: the former tool had none to write a rule on.
    assert _gated({**LLM_CALL, "wait": False}, whole, tool=former)
    assert not _gated(LLM_CALL, other, tool=former)
    assert not _gated(_unlock(name=LOCK), tool=former)
    assert not _allows(LLM_CALL, "allow", former)
    # A call that names no tool had no ``command`` there either.
    lists = {"llm_api": LLM_CALL["llm_api"]}
    assert _gated(lists, Predicate(path="args", op="eq", value=lists), tool=former)
    assert not _gated(lists, Predicate(path="args.command", op="exists"), tool=former)


async def test_a_gate_on_the_former_tools_llm_api_holds_only_those_calls() -> None:
    """A rule written while ha_manage_pipeline took ``llm_api`` holds the LLM
    API calls ha_call_assist makes now, and no pipeline command."""
    ran: list[str] = []
    queue = ApprovalQueue()
    server = FastMCP("former-llm-tool-test")

    @server.tool(name="ha_manage_pipeline", annotations={"readOnlyHint": False})
    async def pipeline(command: str | None = None) -> dict[str, bool]:
        ran.append("ha_manage_pipeline")
        return {"ran": True}

    @server.tool(name=TOOL, annotations={"readOnlyHint": False})
    async def assist(tool: str, data: dict[str, Any], llm_api: str) -> dict[str, bool]:
        ran.append(TOOL)
        return {"ran": True}

    on_the_api = Rule(
        tool_name="ha_manage_pipeline",
        when=[Predicate(path="args.llm_api", op="eq", value=LLM_CALL["llm_api"])],
    )
    server.add_middleware(gate(Policy(rules=[on_the_api]), queue))
    async with Client(server) as mcp:
        await mcp.call_tool(TOOL, LLM_CALL, raise_on_error=False)
        await mcp.call_tool(
            "ha_manage_pipeline", {"command": "cloud/status"}, raise_on_error=False
        )

    assert ran == ["ha_manage_pipeline"]
    assert [entry.args for entry in queue.list_pending()] == [LLM_CALL]


async def _run_under(
    client: HomeAssistantClient, policy: Policy, *calls: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The ``data`` of the calls that ran without approval, and of those still
    to be approved, as the approver is shown it."""
    ran: list[dict[str, Any]] = []
    queue = ApprovalQueue()
    server = FastMCP("blank-field-test")

    @server.tool(name=TOOL, annotations={"readOnlyHint": False})
    async def call(tool: str, data: dict[str, Any]) -> dict[str, bool]:
        ran.append(data)
        return {"ran": True}

    server.add_middleware(gate(policy, queue, get_client=lambda: client))
    async with Client(server) as mcp:
        for data in calls:
            await mcp.call_tool(TOOL, _unlock(**data), raise_on_error=False)
    return ran, [entry.args["data"] for entry in queue.list_pending()]


@pytest.fixture
async def _assist(hass: HomeAssistant) -> None:
    await set_up_assist(hass)


@pytest.mark.usefixtures("_assist")
async def test_a_blank_field_is_judged_as_home_assistant_reads_it(
    component_core_client: HomeAssistantClient,
) -> None:
    """Home Assistant takes it as not given, so the call reaches the locks too."""
    locks = Rule(
        tool_name=TOOL,
        when=[Predicate(path="args.data.domain", op="eq", value="lock")],
    )
    blank, fans = {"area": "Hall", "domain": " "}, {"area": "Hall", "domain": "fan"}

    ran, _ = await _run_under(component_core_client, Policy(rules=[locks]), blank, fans)

    assert ran == [fans]


@pytest.mark.usefixtures("_assist")
async def test_an_llm_api_tools_blank_argument_is_judged_as_sent(
    component_core_client: HomeAssistantClient,
) -> None:
    """Only Assist's own tools take a blank field as one not given."""
    blank = {**LLM_CALL, "data": {"template": ""}}
    on_blank = Rule(
        tool_name=TOOL,
        when=[Predicate(path="args.data.template", op="eq", value="")],
    )
    ran: list[dict[str, Any]] = []
    queue = ApprovalQueue()
    server = FastMCP("llm-blank-field-test")

    @server.tool(name=TOOL, annotations={"readOnlyHint": False})
    async def assist(tool: str, data: dict[str, Any], llm_api: str) -> dict[str, bool]:
        ran.append(data)
        return {"ran": True}

    client = component_core_client
    server.add_middleware(
        gate(Policy(rules=[on_blank]), queue, get_client=lambda: client)
    )
    async with Client(server) as mcp:
        await mcp.call_tool(TOOL, blank, raise_on_error=False)

    assert ran == []
    assert [entry.args for entry in queue.list_pending()] == [blank]


@pytest.mark.usefixtures("_assist")
async def test_a_whole_object_is_compared_with_its_blank_fields(
    component_core_client: HomeAssistantClient,
) -> None:
    plain, blank = {"name": LOCK}, {"name": LOCK, "area": ""}

    def rule(value: dict[str, Any]) -> list[Rule]:
        return [
            Rule(
                tool_name=TOOL,
                when=[Predicate(path="args.data", op="eq", value=value)],
            )
        ]

    held = Policy(rules=rule(blank))
    outcome = [plain], [blank]
    assert await _run_under(component_core_client, held, plain, blank) == outcome
    approved = Policy(rules=rule(plain), rule_effect="allow")
    assert await _run_under(component_core_client, approved, plain, blank) == outcome


def test_a_rule_on_the_domain_holds_a_call_that_does_not_give_it() -> None:
    lock = Predicate(path="args.data.domain", op="eq", value="lock")
    for reaches_the_lock in (_unlock(name=LOCK), _unlock(area="Hall"), _unlock()):
        assert _gated(reaches_the_lock, lock)
    assert not _gated(_unlock(name="light.hall"), lock)
    assert not _approved(_unlock(area="Hall"), lock)
    assert _approved(_unlock(name=LOCK), lock)


def test_listing_the_tools_reaches_no_entity() -> None:
    assert not _gated({}, ON_THE_LOCK)
    assert not has_unseen_targets(TOOL, {})
