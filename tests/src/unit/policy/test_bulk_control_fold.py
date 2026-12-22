"""The merged ``ha_call_service`` policy surface (#2632).

A ``target`` that names an area, floor, device or label resolves inside the
tool, so a rule on the entities cannot see what the call will reach and the
dynamic-target fail-safe holds it. Effective domains, services and entity IDs
from ``target``, ``data`` and every ``operations`` row are judged by rules
written against the single-call vocabulary.

``ha_bulk_control`` is retired. Its old name still routes through the rename
middleware, but stored rules for it are not re-keyed to ``ha_call_service``:
the merged tool has a wider surface. A require-approval rule for the old name
holds every ``ha_call_service`` call until rewritten; an allow rule for the old
name approves nothing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ha_mcp.policy.evaluator import (
    RetiredToolRule,
    Verdict,
    evaluate,
    find_matching_rule,
    has_dynamic_service_targets,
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
        "args",
        [
            {"target": {"area_id": "entry"}},
            {"target": {"floor_id": "ground"}},
            {"target": {"device_id": "device-1"}},
            {"target": {"label_id": "security"}},
            {"target": {"area_id": ["entry", "hall"]}},
            {"target": {"entity_id": "{{ states('sensor.which') }}"}},
            {"data": {"area_id": "entry"}},
            {"data": {"entity_id": "{{ states('sensor.which') }}"}},
            {"entity_id": "{{ states('sensor.which') }}"},
            {
                "operations": [
                    {
                        "domain": "light",
                        "service": "turn_on",
                        "target": {"area_id": "hall"},
                    }
                ]
            },
            {
                "operations": [
                    {
                        "domain": "light",
                        "service": "turn_on",
                        "data": {"floor_id": "ground"},
                    }
                ]
            },
            {
                "operations": [
                    {
                        "domain": "light",
                        "service": "turn_on",
                        "entity_id": "{{ states('sensor.which') }}",
                    }
                ]
            },
        ],
    )
    def test_a_scope_or_template_is_dynamic(self, args: dict) -> None:
        assert has_dynamic_service_targets("ha_call_service", args)

    @pytest.mark.parametrize(
        "args",
        [
            {"target": {"entity_id": "light.kitchen"}},
            {"target": {"entity_id": ["light.a", "light.b"]}},
            {"entity_id": "light.kitchen"},
            {"entity_id": "light.a", "target": {"entity_id": "light.b"}},
            {"data": {"entity_id": "light.a"}},
            {"domain": "light", "service": "turn_on"},
            {"target": {}},
            {"target": {"area_id": ""}},
            {
                "operations": [
                    {"domain": "light", "service": "off", "entity_id": "light.a"}
                ]
            },
            {
                "operations": [
                    {
                        "domain": "light",
                        "service": "off",
                        "target": {"entity_id": "light.a"},
                    }
                ]
            },
            {"operations": [{"domain": "light", "service": "off"}]},
        ],
    )
    def test_an_explicit_entity_or_bare_call_is_static(self, args: dict) -> None:
        assert not has_dynamic_service_targets("ha_call_service", args)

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


class TestEffectiveServiceTargets:
    """Rules see all effective domains, services and entity IDs."""

    @staticmethod
    def _rule(path: str, op: str, value: object) -> Policy:
        return Policy(
            rules=[
                Rule(
                    tool_name="ha_call_service",
                    when=[Predicate(path=path, op=op, value=value)],  # type: ignore[arg-type]
                )
            ]
        )

    def test_a_rule_on_entity_id_sees_data_target_entity(self) -> None:
        policy = self._rule("args.entity_id", "eq", "lock.front")

        assert (
            evaluate(
                "ha_call_service",
                {
                    "domain": "lock",
                    "service": "unlock",
                    "data": {"entity_id": "lock.front"},
                },
                policy,
            )
            == Verdict.REQUIRE_APPROVAL
        )
        assert (
            evaluate(
                "ha_call_service",
                {
                    "domain": "lock",
                    "service": "unlock",
                    "data": {"entity_id": "lock.back"},
                },
                policy,
            )
            == Verdict.ALLOW
        )

    @pytest.mark.parametrize(
        ("path", "value"),
        [
            ("args.domain", "lock"),
            ("args.service", "unlock"),
            ("args.entity_id", "lock.front"),
        ],
    )
    def test_top_level_vocabulary_judges_an_operations_row(
        self, path: str, value: str
    ) -> None:
        policy = self._rule(path, "eq", value)
        args = {
            "operations": [
                {
                    "domain": "lock",
                    "service": "unlock",
                    "entity_id": "lock.front",
                }
            ]
        }

        assert evaluate("ha_call_service", args, policy) == Verdict.REQUIRE_APPROVAL

    def test_a_rule_judges_every_row_of_a_batch(self) -> None:
        policy = self._rule("args.entity_id", "eq", "lock.front")
        args = {
            "operations": [
                {"domain": "light", "service": "turn_on", "entity_id": "light.a"},
                {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
            ]
        }

        assert evaluate("ha_call_service", args, policy) == Verdict.REQUIRE_APPROVAL

    def test_a_leading_wildcard_reaches_a_dynamic_target(self) -> None:
        policy = self._rule("args.*.entity_id", "eq", "lock.front")
        args = {
            "domain": "light",
            "service": "turn_on",
            "target": {"area_id": "hall"},
        }

        assert evaluate("ha_call_service", args, policy) == Verdict.REQUIRE_APPROVAL

    def test_operations_domain_path_does_not_gate_another_domain(self) -> None:
        policy = self._rule("args.operations.*.domain", "eq", "lock")
        args = {
            "operations": [
                {
                    "domain": "light",
                    "service": "turn_on",
                    "target": {"area_id": "hall"},
                }
            ]
        }

        assert evaluate("ha_call_service", args, policy) == Verdict.ALLOW

    def test_an_allow_rule_covers_an_operations_row_it_names(self) -> None:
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
                {
                    "operations": [
                        {
                            "domain": "light",
                            "service": "turn_on",
                            "entity_id": "light.a",
                        }
                    ]
                },
                policy,
            )
            == Verdict.ALLOW
        )
        assert (
            evaluate(
                "ha_call_service",
                {
                    "operations": [
                        {
                            "domain": "light",
                            "service": "turn_on",
                            "target": {"area_id": "hall"},
                        }
                    ]
                },
                policy,
            )
            == Verdict.REQUIRE_APPROVAL
        )


class TestARetiredToolRuleIsNotRekeyed:
    """``load_policy`` leaves ``ha_bulk_control`` rules on the retired name.

    The merged tool has a wider surface (single calls and ``ws_command``), so
    re-keying an old rule would grant or gate more than the operator wrote. A
    require-approval rule for the old name holds every ``ha_call_service`` call
    until rewritten, and an allow rule for it approves nothing.
    """

    @staticmethod
    def _write(tmp_path: Path, rules: list[dict], **policy: object) -> Policy:
        (tmp_path / POLICY_FILENAME).write_text(
            json.dumps({"rules": rules, **policy}), encoding="utf-8"
        )
        return load_policy(tmp_path)

    def test_a_bare_bulk_rule_stays_on_the_retired_name(self, tmp_path: Path) -> None:
        policy = self._write(tmp_path, [{"tool_name": "ha_bulk_control"}])

        (rule,) = policy.rules
        assert rule.tool_name == "ha_bulk_control"

    def test_a_bulk_rule_holds_every_merged_call(self, tmp_path: Path) -> None:
        policy = self._write(
            tmp_path,
            [
                {
                    "tool_name": "ha_bulk_control",
                    "when": [{"path": "args.domain", "op": "eq", "value": "lock"}],
                }
            ],
        )

        for args in (
            {"domain": "light", "service": "turn_on", "entity_id": "light.a"},
            {
                "operations": [
                    {"domain": "light", "service": "off", "entity_id": "light.a"}
                ]
            },
            {"ws_command": {"type": "config/entity_registry/list"}},
        ):
            assert evaluate("ha_call_service", args, policy) == (
                Verdict.REQUIRE_APPROVAL
            )

    def test_the_matched_rule_says_the_tool_is_retired(self, tmp_path: Path) -> None:
        policy = self._write(
            tmp_path,
            [
                {
                    "tool_name": "ha_bulk_control",
                    "when": [{"path": "args.selector", "op": "exists"}],
                }
            ],
        )

        rule = find_matching_rule(
            "ha_call_service",
            {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
            policy,
            DECLARED,
        )

        assert isinstance(rule, RetiredToolRule)
        assert rule.retired_tool == "ha_bulk_control"
        assert rule.replacement_tool == "ha_call_service"
        reason = matched_rule_payload(rule)["reason"]
        assert "retired tool 'ha_bulk_control'" in reason
        assert "wider surface" in reason
        assert "rewrite or remove it" in reason

    def test_an_allow_rule_for_the_retired_tool_approves_nothing(
        self, tmp_path: Path
    ) -> None:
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
            == Verdict.REQUIRE_APPROVAL
        )
        assert (
            find_matching_rule(
                "ha_call_service",
                {"domain": "lock", "service": "unlock", "entity_id": "lock.front"},
                policy,
                DECLARED,
            )
            is None
        )
