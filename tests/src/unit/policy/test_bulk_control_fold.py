"""The merged write tool's policy surface (#2632).

Two things the fold must keep: a ``target`` that names an area, floor, device or
label resolves inside the tool, so a rule on the entities cannot see what the
call will reach; and a rule written for ``ha_bulk_control`` keeps gating the
tool that runs those writes now.

``ha_bulk_control`` is still registered while a client's tool list catches up,
so the fold is not ``RENAMED_TOOLS`` -- that table would dispatch its
``selector``/``action`` call to a tool that does not take them. The fold widens
gating only, and never an allow list: approving the bulk tool must not approve
every ``ha_call_service`` call.
"""

from __future__ import annotations

import pytest

from ha_mcp.policy.evaluator import (
    RetiredArgumentRule,
    Verdict,
    evaluate,
    find_matching_rule,
    has_dynamic_selector_targets,
    matched_rule_payload,
)
from ha_mcp.policy.model import Policy, Predicate, Rule


class TestMergedToolDynamicTargets:
    """``ha_call_service``'s scope targets resolve after the gate."""

    LOCK_ENTITY = Policy(
        rules=[
            Rule(
                tool_name="ha_call_service",
                when=[Predicate(path="args.entity_id", op="eq", value="lock.front")],
            )
        ]
    )

    @pytest.mark.parametrize(
        "member",
        [
            {"area_id": "entry"},
            {"floor_id": "ground"},
            {"device_id": "device-1"},
            {"label_id": "security"},
            {"area_id": ["entry", "hall"]},
        ],
    )
    def test_a_scope_member_is_dynamic(self, member):
        assert has_dynamic_selector_targets("ha_call_service", {"target": member})

    @pytest.mark.parametrize(
        "args",
        [
            {"target": {"entity_id": "light.kitchen"}},
            {"target": {"entity_id": ["light.a", "light.b"]}},
            {"entity_id": "light.kitchen"},
            {"entity_id": "light.a", "target": {"entity_id": "light.b"}},
            {"domain": "light", "service": "turn_on"},
            {"target": {}},
            {"target": {"area_id": ""}},
            {"operations": [{"entity_id": "light.a", "action": "off"}]},
        ],
    )
    def test_an_entity_or_bare_call_is_static(self, args):
        assert not has_dynamic_selector_targets("ha_call_service", args)

    def test_an_entity_rule_cannot_see_what_a_scope_target_reaches(self):
        """The area holds the lock the rule names, and the rule never saw it."""
        args = {
            "domain": "lock",
            "service": "unlock",
            "target": {"area_id": "entry"},
        }

        assert evaluate("ha_call_service", args, self.LOCK_ENTITY) == (
            Verdict.REQUIRE_APPROVAL
        )

    def test_the_same_rule_still_judges_an_entity_call_exactly(self):
        light = {"domain": "light", "service": "turn_on", "entity_id": "light.a"}
        lock = {"domain": "lock", "service": "unlock", "entity_id": "lock.front"}

        assert evaluate("ha_call_service", light, self.LOCK_ENTITY) == Verdict.ALLOW
        assert evaluate("ha_call_service", lock, self.LOCK_ENTITY) == (
            Verdict.REQUIRE_APPROVAL
        )

    def test_a_domain_rule_keeps_its_condition_on_a_scope_call(self):
        """A rule over a field fixed at gate time is not broadened into a gate."""
        policy = Policy(
            rules=[
                Rule(
                    tool_name="ha_call_service",
                    when=[Predicate(path="args.domain", op="eq", value="lock")],
                )
            ]
        )
        args = {
            "domain": "light",
            "service": "turn_on",
            "target": {"area_id": "hall"},
        }

        assert evaluate("ha_call_service", args, policy) == Verdict.ALLOW

    def test_an_allow_list_rule_does_not_approve_a_scope_call(self):
        policy = Policy(
            rule_effect="allow",
            rules=[
                Rule(
                    tool_name="ha_call_service",
                    when=[Predicate(path="args.entity_id", op="eq", value="light.a")],
                )
            ],
        )

        assert (
            evaluate(
                "ha_call_service",
                {"domain": "light", "service": "turn_on", "entity_id": "light.a"},
                policy,
            )
            == Verdict.ALLOW
        )
        assert (
            evaluate(
                "ha_call_service",
                {
                    "domain": "light",
                    "service": "turn_on",
                    "target": {"area_id": "hall"},
                },
                policy,
            )
            == Verdict.REQUIRE_APPROVAL
        )


class TestAFoldedBulkRuleStillGates:
    """A rule written for ``ha_bulk_control`` holds the tool its writes moved to."""

    DECLARED = frozenset(
        {
            "domain",
            "service",
            "entity_id",
            "target",
            "data",
            "return_response",
            "wait",
            "verbose",
            "result_fields",
            "result_attribute_keys",
            "ws_command",
            "operations",
            "parallel",
        }
    )
    SELECTOR_RULE = Policy(
        rules=[
            Rule(
                tool_name="ha_bulk_control",
                when=[Predicate(path="args.selector.domain", op="eq", value="lock")],
            )
        ]
    )

    def test_a_bare_bulk_rule_gates_the_merged_call(self):
        policy = Policy(rules=[Rule(tool_name="ha_bulk_control")])
        args = {"domain": "light", "service": "turn_on", "entity_id": "light.a"}

        assert evaluate("ha_call_service", args, policy) == Verdict.REQUIRE_APPROVAL

    def test_the_merged_batch_keeps_the_bulk_operations_rule(self):
        """The rows have the shape the rule already inspects."""
        policy = Policy(
            rules=[
                Rule(
                    tool_name="ha_bulk_control",
                    when=[
                        Predicate(
                            path="args.operations.*.entity_id",
                            op="regex",
                            value=r"^lock\.",
                        )
                    ],
                )
            ]
        )

        assert (
            evaluate(
                "ha_call_service",
                {"operations": [{"entity_id": "lock.front", "action": "lock"}]},
                policy,
            )
            == Verdict.REQUIRE_APPROVAL
        )
        assert (
            evaluate(
                "ha_call_service",
                {"operations": [{"entity_id": "light.a", "action": "off"}]},
                policy,
            )
            == Verdict.ALLOW
        )

    def test_a_selector_rule_gates_and_says_it_needs_rewriting(self):
        rule = find_matching_rule(
            "ha_call_service",
            {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
            self.SELECTOR_RULE,
            self.DECLARED,
        )

        assert isinstance(rule, RetiredArgumentRule)
        assert (rule.retired_argument, rule.called_tool) == (
            "selector",
            "ha_call_service",
        )
        reason = matched_rule_payload(rule)["reason"]
        assert "ha_bulk_control" in reason
        assert "ha_call_service" in reason

    def test_the_same_rule_still_judges_the_bulk_tool(self):
        assert (
            evaluate(
                "ha_bulk_control",
                {"selector": {"domain": "light"}, "action": "off"},
                self.SELECTOR_RULE,
            )
            == Verdict.ALLOW
        )
        assert (
            evaluate(
                "ha_bulk_control",
                {"selector": {"domain": "lock"}, "action": "lock"},
                self.SELECTOR_RULE,
            )
            == Verdict.REQUIRE_APPROVAL
        )

    def test_an_allow_list_does_not_widen_to_the_merged_tool(self):
        """Approving ha_bulk_control must not approve every ha_call_service call."""
        policy = Policy(rule_effect="allow", rules=[Rule(tool_name="ha_bulk_control")])
        args = {"domain": "lock", "service": "unlock", "entity_id": "lock.front"}

        assert evaluate("ha_call_service", args, policy) == Verdict.REQUIRE_APPROVAL

    def test_an_unrelated_tool_is_not_gated(self):
        policy = Policy(rules=[Rule(tool_name="ha_bulk_control")])

        assert evaluate("ha_get_state", {"entity_id": "light.a"}, policy) == (
            Verdict.ALLOW
        )
