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
    """The floor must be a Core that has what the component calls.

    ``2027.1.0b0`` is the first with the config editors
    (``async_get_config_editor`` of automation, script and scene) and with
    ``parse_datetime_as_utc`` and ``async_resolve_short_config_entry_id`` in
    ``homeassistant.helpers.llm``. On an older one every automation, script and
    scene edit, log time window and flow step fails.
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
    # Supervisor holds back an app install or update below its minimum, so an
    # older install does not get a server that relies on a newer Core.
    # A Docker or pip server warns below the same minimum.
    assert metadata["homeassistant"] == MIN_HOME_ASSISTANT_VERSION
    dev, stable = (
        yaml.safe_load((_REPO_ROOT / app / "config.yaml").read_text())["homeassistant"]
        for app in ("homeassistant-addon-dev", "homeassistant-addon")
    )
    assert dev == metadata["homeassistant"]
    # Supervisor reads the stable app's from master too, so a raised minimum
    # waits there for the release that needs it.
    assert AwesomeVersion(stable) <= AwesomeVersion(dev)

    assert AwesomeVersion(metadata["homeassistant"]) >= AwesomeVersion("2027.1.0b0")


def test_core_has_no_requirements_to_install_for_either_entry() -> None:
    component = _REPO_ROOT / "custom_components" / "ha_mcp_tools"
    manifest = json.loads((component / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["requirements"] == []
