"""Rules written for one entity judge every way ``ha_call_assist`` reaches one.

Assist matches friendly names, areas and floors, so a call can act on an
entity its arguments do not name. A gate must hold for those calls, and an
approval may cover only what it could see.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import Client, FastMCP
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.policy.approval_queue import ApprovalQueue
from ha_mcp.policy.evaluator import evaluate, has_unseen_targets
from ha_mcp.policy.model import Policy, Predicate, Rule

from .._switched_states import set_up_call_action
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


def test_a_rule_on_the_whole_data_object_compares_it_as_sent() -> None:
    whole = Predicate(path="args.data", op="eq", value={"name": LOCK})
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


async def test_a_blank_field_is_judged_as_home_assistant_reads_it(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Home Assistant takes it as not given, so the call reaches the locks too."""
    await set_up_call_action(hass)
    for domain in ("intent", "conversation"):
        assert await async_setup_component(hass, domain, {})
    ran: list[dict[str, Any]] = []
    server = FastMCP("blank-field-test")

    @server.tool(name=TOOL, annotations={"readOnlyHint": False})
    async def call(tool: str, data: dict[str, Any]) -> dict[str, bool]:
        ran.append(data)
        return {"ran": True}

    allowed = Rule(
        tool_name=TOOL,
        when=[Predicate(path="args.data.domain", op="neq", value="lock")],
    )
    server.add_middleware(
        gate(
            Policy(rules=[allowed], rule_effect="allow"),
            ApprovalQueue(),
            get_client=lambda: component_core_client,
        )
    )

    async with Client(server) as client:
        for data in (
            {"area": "Hall", "domain": " "},
            {"area": "Hall", "domain": "fan"},
        ):
            await client.call_tool(TOOL, _unlock(**data), raise_on_error=False)

    assert ran == [{"area": "Hall", "domain": "fan"}]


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
