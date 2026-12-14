"""The merged write tool's policy surface (#2632).

Two things the fold must keep: a ``target`` that names an area, floor, device or
label resolves inside the tool, so a rule on the entities cannot see what the
call will reach; and a policy written for ``ha_bulk_control`` keeps gating the
tool that runs those writes now.

``ha_bulk_control`` is retired in the same release, so the old name is not
kept: the alias middleware answers a call on it with ``ha_call_service``, and
``load_policy`` re-keys every stored rule the same way. Its arguments are not
adapted either -- a ``selector`` rule can never match the merged tool and holds
it until the operator rewrites the rule.
"""

from __future__ import annotations

import json
from pathlib import Path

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
from ha_mcp.policy.persistence import POLICY_FILENAME, load_policy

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
    def test_a_scope_member_is_dynamic(self, member: dict) -> None:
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
    def test_an_entity_or_bare_call_is_static(self, args: dict) -> None:
        assert not has_dynamic_selector_targets("ha_call_service", args)

    def test_an_entity_rule_cannot_see_what_a_scope_target_reaches(self) -> None:
        """The area holds the lock the rule names, and the rule never saw it."""
        args = {
            "domain": "lock",
            "service": "unlock",
            "target": {"area_id": "entry"},
        }

        assert evaluate("ha_call_service", args, self.LOCK_ENTITY) == (
            Verdict.REQUIRE_APPROVAL
        )

    def test_the_same_rule_still_judges_an_entity_call_exactly(self) -> None:
        light = {"domain": "light", "service": "turn_on", "entity_id": "light.a"}
        lock = {"domain": "lock", "service": "unlock", "entity_id": "lock.front"}

        assert evaluate("ha_call_service", light, self.LOCK_ENTITY) == Verdict.ALLOW
        assert evaluate("ha_call_service", lock, self.LOCK_ENTITY) == (
            Verdict.REQUIRE_APPROVAL
        )

    def test_a_domain_rule_keeps_its_condition_on_a_scope_call(self) -> None:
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

    def test_an_allow_list_rule_does_not_approve_a_scope_call(self) -> None:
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


class TestARetiredNameRuleIsRekeyed:
    """``load_policy`` moves a rule written for the retired tool to the merged one.

    ``RenamedToolAliasMiddleware`` answers a call on the retired name with
    ``ha_call_service``, and the same re-keying runs over every stored rule, so
    the gate the operator already set keeps applying to the writes it was set
    for. The rule's ARGUMENTS are not translated: a rule that reads a
    ``selector`` can never match again.
    """

    @staticmethod
    def _write(tmp_path: Path, rules: list[dict], **policy: object) -> Policy:
        (tmp_path / POLICY_FILENAME).write_text(
            json.dumps({"rules": rules, **policy}), encoding="utf-8"
        )
        return load_policy(tmp_path)

    def test_a_bare_bulk_rule_gates_the_merged_call(self, tmp_path: Path) -> None:
        policy = self._write(tmp_path, [{"tool_name": "ha_bulk_control"}])

        (rule,) = policy.rules
        assert rule.tool_name == "ha_call_service"
        assert (
            evaluate(
                "ha_call_service",
                {"domain": "light", "service": "turn_on", "entity_id": "light.a"},
                policy,
            )
            == Verdict.REQUIRE_APPROVAL
        )

    def test_the_batch_keeps_the_bulk_operations_rule(self, tmp_path: Path) -> None:
        """The rows have the shape the rule already inspects, so it still holds."""
        policy = self._write(
            tmp_path,
            [
                {
                    "tool_name": "ha_bulk_control",
                    "when": [
                        {
                            "path": "args.operations.*.entity_id",
                            "op": "regex",
                            "value": r"^lock\.",
                        }
                    ],
                }
            ],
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

    def test_a_selector_rule_says_the_argument_is_gone(self, tmp_path: Path) -> None:
        """No adapter: the rule holds the tool until the operator rewrites it."""
        policy = self._write(
            tmp_path,
            [
                {
                    "tool_name": "ha_bulk_control",
                    "when": [
                        {"path": "args.selector.domain", "op": "eq", "value": "lock"}
                    ],
                }
            ],
        )

        rule = find_matching_rule(
            "ha_call_service",
            {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
            policy,
            DECLARED,
        )

        assert isinstance(rule, RetiredArgumentRule)
        assert rule.retired_argument == "selector"
        reason = matched_rule_payload(rule)["reason"]
        assert "ha_call_service" in reason
        assert "no longer takes" in reason

    def test_an_allow_rule_for_the_retired_tool_now_covers_the_whole_tool(
        self, tmp_path: Path
    ) -> None:
        """Known and intended: the re-keyed bare rule approves the merged tool.

        An allow list written for ``ha_bulk_control`` becomes a rule on
        ``ha_call_service`` itself, so it approves every call of it, not only
        the writes the old tool could make. The rule is visible in the editor
        under the name it now gates, so narrowing it is a visible change.
        """
        policy = self._write(
            tmp_path,
            [{"tool_name": "ha_bulk_control"}],
            rule_effect="allow",
        )

        assert (
            evaluate(
                "ha_call_service",
                {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
                policy,
            )
            == Verdict.ALLOW
        )
