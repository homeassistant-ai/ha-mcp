"""Static compatibility checks for the custom component."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import yaml
from awesomeversion import AwesomeVersion

from ha_mcp.core_floor import MIN_HOME_ASSISTANT_VERSION

_REPO_ROOT = Path(__file__).parents[3]


def test_hacs_requires_supported_home_assistant_version() -> None:
    """The floor must be one every manifest requirement can resolve on.

    Core installs a custom integration's requirements under its own
    ``package_constraints.txt``, so a requirement the constraints contradict
    fails to install and the integration does not load at all -- tools-only
    entries included, since requirements are installed before the entry type
    is known.

    Across all 106 release tags from 2024.11.0 to 2026.9.0, ``2026.7.0`` is
    the first whose pin -- ``voluptuous-openapi==0.4.1`` -- the manifest
    requirement resolves against; every earlier release pins a lower version,
    and from 2026.9.0 Core has no such pin at all, having moved to
    ``probatio`` (#2361).
    """
    metadata = json.loads((_REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))

    # The runtime floor the config flow enforces for the in-process server
    # entry must not admit a Core the integration cannot load on. const.py is
    # loaded by path, without the component package.
    const_path = _REPO_ROOT / "custom_components" / "ha_mcp_tools" / "const.py"
    spec = importlib.util.spec_from_file_location("ha_mcp_tools_const", const_path)
    assert spec is not None and spec.loader is not None
    const = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(const)
    assert metadata["homeassistant"] == const.MIN_EMBEDDED_HOME_ASSISTANT_VERSION
    # Supervisor holds back an app install or update below its minimum, so a
    # 2026.11 install does not get a server that relies on 2026.12.
    # A Docker or pip server warns below the same minimum.
    assert metadata["homeassistant"] == MIN_HOME_ASSISTANT_VERSION
    for app in ("homeassistant-addon", "homeassistant-addon-dev"):
        config = yaml.safe_load((_REPO_ROOT / app / "config.yaml").read_text())
        assert config["homeassistant"] == metadata["homeassistant"], app

    assert AwesomeVersion(metadata["homeassistant"]) >= AwesomeVersion("2026.7.0")


def test_manifest_declares_the_pre_probatio_schema_converter() -> None:
    """The ingest layer is a declared requirement, not an accident of Core.

    ``llm_api._schema_converter`` prefers ``voluptuous_openapi`` and falls back
    to ``probatio.from_openapi``, whose OpenAPI codec cannot express the node
    it builds for an integer -- a numeric parameter then reaches the agent as a
    string, an empty schema or a plain number. Core 2026.9 stopped shipping
    voluptuous-openapi, so from there the manifest requirement is the only
    thing that installs it: dropping the requirement as an unused dependency
    would put that fallback back in the path with every test still green
    (#2361).

    Asserted beside the ``hacs.json`` minimum above because the two constrain each other:
    Core resolves this requirement against the constraints of the oldest
    release the floor admits.
    """
    manifest = json.loads(
        (_REPO_ROOT / "custom_components" / "ha_mcp_tools" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )

    assert "voluptuous-openapi>=0.4.1" in manifest["requirements"]
