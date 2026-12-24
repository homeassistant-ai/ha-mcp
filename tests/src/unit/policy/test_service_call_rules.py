"""Rules written for one service call judge every way ``ha_call_service`` makes one.

An entity can be named in ``entity_id``, ``target`` or ``data``, or reached
without being named. A gate must hold for all of them, and an
approval may cover only what it could see.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.const import TargetKey

from ha_mcp.policy.evaluator import evaluate
from ha_mcp.policy.model import Policy, Predicate

TOOL = "ha_call_service"
LOCK = "lock.front"
REGISTRY_ID = "b3ab1188192ffc2fffa56205d0dc6504"


def _allows(args: dict[str, Any], effect: str, *when: Predicate) -> bool:
    policy = Policy.model_validate(
        {
            "rule_effect": effect,
            "rules": [
                {"tool_name": TOOL, "when": [p.model_dump(mode="json") for p in when]}
            ],
        }
    )
    return bool(evaluate(TOOL, args, policy) == "allow")


def _gated(args: dict[str, Any], *when: Predicate) -> bool:
    return not _allows(args, "require_approval", *when)


def _approved(args: dict[str, Any], *when: Predicate) -> bool:
    return _allows(args, "allow", *when)


def _call(domain: str = "lock", **fields: Any) -> dict[str, Any]:
    return {"domain": domain, "service": "turn_on", **fields}


ON_THE_LOCK = Predicate(path="args.entity_id", op="eq", value=LOCK)
ANY_LOCK = Predicate(path="args.domain", op="in", value=["lock"])

NAMED = [
    pytest.param(_call(entity_id=LOCK), id="entity_id"),
    pytest.param(_call(target={"entity_id": LOCK}), id="target"),
    pytest.param(_call(target={"entity_id": [LOCK]}), id="target-list"),
    pytest.param(_call(data={"entity_id": LOCK}), id="data"),
]
UNNAMED = [
    # Read from Core, so that a target key it adds is judged here.
    *(
        pytest.param(_call(target={key.value: "x"}), id=key.value)
        for key in TargetKey
        if key != TargetKey.ENTITY_ID
    ),
    pytest.param(_call(data={"label_id": "doors"}), id="label-in-data"),
    pytest.param(_call(entity_id="all"), id="all"),
    pytest.param(_call(entity_id="ALL"), id="all-in-capitals"),
    pytest.param(_call(entity_id=REGISTRY_ID), id="registry-id"),
    pytest.param(_call(entity_id=f"lock.back,{REGISTRY_ID}"), id="registry-id-in-list"),
    pytest.param(_call(entity_id="{{ my_lock }}"), id="template"),
]


@pytest.mark.parametrize("args", NAMED)
def test_an_entity_rule_reads_every_place_an_entity_is_named(
    args: dict[str, Any],
) -> None:
    assert _gated(args, ON_THE_LOCK)
    assert _approved(args, ON_THE_LOCK)


@pytest.mark.parametrize("args", UNNAMED)
def test_an_entity_reached_without_its_name_is_gated_and_never_approved(
    args: dict[str, Any],
) -> None:
    assert _gated(args, ON_THE_LOCK)
    assert not _approved(args, ON_THE_LOCK)


@pytest.mark.parametrize(
    "path", ["args.*.entity_id", "args.target.entity_id", "args.target.entity_id.*"]
)
def test_a_rule_on_the_target_block_cannot_see_an_areas_entities(path: str) -> None:
    rule = Predicate(path=path, op="eq", value=LOCK)
    assert _gated(_call(target={"area_id": "hall"}), rule)


@pytest.mark.parametrize("entity_id", ["all", REGISTRY_ID])
def test_a_rule_on_the_data_block_cannot_see_an_unnamed_entity(entity_id: str) -> None:
    rule = Predicate(path="args.data.entity_id", op="eq", value=LOCK)
    assert _gated(_call(data={"entity_id": entity_id}), rule)
    assert not _gated(_call(data={"entity_id": "lock.back"}), rule)


def test_an_area_is_approved_by_a_rule_on_that_area_only() -> None:
    hall = Predicate(path="args.target.area_id", op="eq", value="hall")
    assert _approved(_call(target={"area_id": "hall"}), hall)
    assert not _approved(_call(target={"area_id": "attic"}), hall)


def test_a_template_in_place_of_a_block_is_gated_by_the_rule_that_reads_in_it() -> None:
    """``scene.apply`` with its entities from a template passed such a rule."""
    rule = Predicate(path="args.data.entities.*~", op="regex", value="^lock[.]")
    assert _gated(_call("scene", data={"entities": "{{ saved }}"}), rule)
    assert not _gated(_call("scene", data={"entities": {"light.a": "on"}}), rule)


def test_a_templated_field_name_is_gated_by_the_rules_that_read_a_field() -> None:
    """Home Assistant renders the names in ``data`` too."""
    bright = Predicate(path="args.data.brightness", op="gt", value=100)
    data = {"{{ 'brightness' }}": 255}
    assert _gated(_call("light", data=data), bright)
    assert _gated(_call("light", data=data), ON_THE_LOCK)
    assert not _gated(_call("light", data={"brightness": 5}), bright)


def test_a_rule_the_gate_can_judge_keeps_its_condition_for_an_area() -> None:
    assert not _gated(_call("light", target={"area_id": "hall"}), ANY_LOCK)


def test_a_templated_value_is_gated_by_the_rule_that_reads_it() -> None:
    hot = Predicate(path="args.data.temperature", op="gt", value=25)
    assert _gated(_call("climate", data={"temperature": "{{ 30 }}"}), hot)
    assert not _gated(_call("climate", data={"temperature": 20}), hot)


def test_an_unrelated_entity_runs() -> None:
    assert not _gated(_call("light", entity_id="light.a"), ON_THE_LOCK)
    assert not _gated(_call("notify", data={"message": "hi"}), ON_THE_LOCK)
