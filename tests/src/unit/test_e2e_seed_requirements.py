"""Manifest requirements for the shared E2E fixtures."""

from __future__ import annotations

import json

from tests.src.e2e._conftest_seed import _collect_manifest_requirements


def _config(tmp_path, requirements: list[str]):
    component = tmp_path / "custom_components" / "ha_mcp_tools"
    component.mkdir(parents=True)
    (component / "manifest.json").write_text(json.dumps({"requirements": requirements}))
    return tmp_path


def test_requirements_are_collected_from_component_manifests(tmp_path) -> None:
    config = _config(tmp_path, ["mcp>=1.24.0", "ha-mcp==8.6.0"])
    assert _collect_manifest_requirements(config) == ["mcp>=1.24.0", "ha-mcp==8.6.0"]
