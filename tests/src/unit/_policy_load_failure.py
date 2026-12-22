"""Make the tool security rules fail to load, for a server built after it."""

import sys

import pytest

import ha_mcp.policy
import ha_mcp.policy.evaluator  # binds the attribute removed below


def rules_fail_to_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(ha_mcp.policy, "evaluator")
    monkeypatch.setitem(sys.modules, "ha_mcp.policy.evaluator", None)
