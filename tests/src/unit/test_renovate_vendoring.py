"""Guard the commands Renovate's post-upgrade tasks may run."""

import json
import re
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from packaging.utils import canonicalize_name

_ROOT = Path(__file__).resolve().parents[3]
_PIN_FILE = "src/ha_mcp/_vendor/requirements.txt"
_WHEEL_FILE = "custom_components/ha_mcp_tools/bundle/wheels.json"
_WHEEL_LOCK_COMMAND = "uv lock --upgrade-package={{{depName}}}=={{{newValue}}}"
_WEBSOCKETS_COMMAND = "python3 -I scripts/vendor_websockets.py"
_FASTMCP_COMMAND = (
    "uv run --no-project --with packaging python -I scripts/vendor_fastmcp.py"
)
_LOCK_SYNC_COMMAND = "uv run --no-project --with packaging python -I scripts/check_ha_constraint_alignment.py --sync-lock"
_PIN_SYNC_COMMAND = "uv run --no-project --with packaging python -I scripts/sync_dev_integration_pins.py"
_CAPS_SYNC_COMMAND = "uv run --no-project --with packaging --with zstandard python -I scripts/sync_ha_image_caps.py"
_BUNDLE_COMMAND = "uv run --no-project --with packaging --with pyyaml python -I scripts/bundle_component.py"


class _Hook(NamedTuple):
    packages: list[str]
    commands: list[str]
    file_filters: list[str]
    tools: dict[str, dict[str, str]]
    python: str


_HOOKS = {
    _WEBSOCKETS_COMMAND: _Hook(
        packages=["websockets"],
        commands=[_WEBSOCKETS_COMMAND, _BUNDLE_COMMAND],
        file_filters=[
            "src/ha_mcp/_vendor/websockets/**",
            ".github/dependabot.yml",
            "custom_components/ha_mcp_tools/bundle/wheels.json",
        ],
        tools={"python": {}, "uv": {}},
        python=">=3.14,<3.15",
    ),
    # The generator raises pyproject.toml floors, so the lock must follow; uv
    # lock resolves the dev group's homeassistant, which needs Python 3.14.2 or later.
    _FASTMCP_COMMAND: _Hook(
        packages=["fastmcp-slim", "mcp", "mcp-types"],
        commands=[_FASTMCP_COMMAND, "uv lock", _BUNDLE_COMMAND],
        file_filters=[
            "src/ha_mcp/_vendor/fastmcp/**",
            "src/ha_mcp/_vendor/mcp/**",
            "src/ha_mcp/_vendor/mcp_types/**",
            "pyproject.toml",
            "uv.lock",
            ".github/dependabot.yml",
            "custom_components/ha_mcp_tools/bundle/wheels.json",
        ],
        tools={"python": {}, "uv": {}},
        python=">=3.14.2,<3.15",
    ),
}


def _configuration() -> tuple[dict, dict]:
    config = json.loads((_ROOT / "renovate.json").read_text())
    workflow = yaml.safe_load((_ROOT / ".github/workflows/renovate.yml").read_text())
    action = next(
        step
        for step in workflow["jobs"]["renovate"]["steps"]
        if step.get("name") == "Self-hosted Renovate"
    )
    return config, action["env"]


def test_each_vendoring_hook_is_scoped_to_its_private_pins() -> None:
    config, _ = _configuration()
    rules = {
        rule["postUpgradeTasks"]["commands"][0]: rule
        for rule in config["packageRules"]
        if "postUpgradeTasks" in rule and rule.get("matchFileNames") == [_PIN_FILE]
    }
    assert set(rules) == set(_HOOKS), "one regeneration hook per vendoring script"
    for command, hook in _HOOKS.items():
        rule = rules[command]
        assert rule["matchManagers"] == ["custom.regex"]
        assert rule["matchDatasources"] == ["pypi"]
        assert rule["matchPackageNames"] == hook.packages
        assert rule["matchFileNames"] == [_PIN_FILE]
        assert rule["postUpgradeTasks"]["commands"] == hook.commands
        assert rule["postUpgradeTasks"]["fileFilters"] == hook.file_filters
        assert rule["postUpgradeTasks"]["installTools"] == hook.tools
        assert rule["constraints"]["python"] == hook.python
        # Update mode retains the matched upgrade's Python constraint in 44.50.1.
        assert rule["postUpgradeTasks"]["executionMode"] == "update"
        assert "minimumReleaseAge" not in rule
        assert "schedule" not in rule


def test_vendored_fastmcp_packages_update_together() -> None:
    config, _ = _configuration()
    rule = next(
        r
        for r in config["packageRules"]
        if _FASTMCP_COMMAND in r.get("postUpgradeTasks", {}).get("commands", [])
    )
    assert rule["groupName"] == "vendored fastmcp"


def test_renovate_tracks_each_bundled_distribution_once_and_dependabot_ignores_it():
    config, _ = _configuration()
    manager = next(
        m
        for m in config["customManagers"]
        if any(re.fullmatch(p[1:-1], _WHEEL_FILE) for p in m["managerFilePatterns"])
    )
    inventory = (_ROOT / _WHEEL_FILE).read_text()
    names = [
        canonicalize_name(match["depName"])
        for match in re.finditer(_js(manager["matchStrings"][0]), inventory)
    ]
    wheels = {
        canonicalize_name(Path(path).name.split("-")[0])
        for path in json.loads(inventory)
    }
    assert sorted(names) == sorted(wheels)
    updates = yaml.safe_load((_ROOT / ".github/dependabot.yml").read_text())["updates"]
    ignores = next(
        entry["ignore"] for entry in updates if entry["package-ecosystem"] == "uv"
    )
    assert wheels <= {
        item["dependency-name"] for item in ignores if "update-types" not in item
    }
    rule, monty = [
        r for r in config["packageRules"] if r.get("matchFileNames") == [_WHEEL_FILE]
    ]
    assert rule["postUpgradeTasks"]["commands"] == [
        _WHEEL_LOCK_COMMAND,
        _BUNDLE_COMMAND,
    ]
    assert monty["matchPackageNames"] == ["pydantic_monty"] and not monty["enabled"]


@pytest.mark.parametrize(
    "command",
    [
        _WEBSOCKETS_COMMAND + " --extra",
        _FASTMCP_COMMAND + " --extra",
        _WEBSOCKETS_COMMAND + "; echo unsafe",
        "echo unsafe && " + _FASTMCP_COMMAND,
        "python3 -I scripts/vendor_websocketsXpy",
        "uv run --no-project --with packaging python -I scripts/vendor_fastmcpXpy",
        "python3 scripts/vendor_websockets.py",
        "python3 scripts/vendor_fastmcp.py",
        "python3 -I scripts/vendor_fastmcp.py",
        "uv run --no-project --with packaging python scripts/vendor_fastmcp.py",
        "python3 -I scripts/another_script.py",
        "uv lock --upgrade",
        "uv lock --upgrade-package=aiofile==3.12.3 --upgrade",
        "uv lock --upgrade-package=aiofile@https://example.invalid",
        "uv lock; echo unsafe",
        _LOCK_SYNC_COMMAND + " --extra",
        "uv run --no-project --with packaging python -I scripts/other.py",
        _PIN_SYNC_COMMAND + " --extra",
        _CAPS_SYNC_COMMAND + " --extra",
        _BUNDLE_COMMAND + " --extra",
    ],
)
def test_a_variant_of_a_post_upgrade_command_is_not_authorized(command: str) -> None:
    _, env = _configuration()
    patterns = json.loads(env.get("RENOVATE_ALLOWED_COMMANDS", "[]"))
    assert not any(re.search(pattern, command) for pattern in patterns)
    assert env.get("RENOVATE_ALLOW_SHELL_EXECUTOR_FOR_POST_UPGRADE_COMMANDS") == "false"


def test_every_configured_post_upgrade_command_is_authorized() -> None:
    # Renovate refuses a command the scanner does not allow, and the update
    # then carries an artifact error instead of the regenerated files.
    config, env = _configuration()
    patterns = json.loads(env["RENOVATE_ALLOWED_COMMANDS"])
    commands = [
        command
        for rule in config["packageRules"]
        for command in rule.get("postUpgradeTasks", {}).get("commands", [])
    ]
    assert {
        _WEBSOCKETS_COMMAND,
        _FASTMCP_COMMAND,
        _PIN_SYNC_COMMAND,
        _CAPS_SYNC_COMMAND,
        _BUNDLE_COMMAND,
        "uv lock",
        _LOCK_SYNC_COMMAND,
    } <= set(commands)
    for command in commands:
        rendered = command.replace("{{{depName}}}", "py_key_value_aio").replace(
            "{{{newValue}}}", "0.5.0"
        )
        assert any(re.search(pattern, rendered) for pattern in patterns), rendered


def test_core_bump_syncs_integration_pins_before_it_locks() -> None:
    # uv lock reads pyproject.toml, so pins synced after it would leave the
    # lock on the old Core's versions.
    config, _ = _configuration()
    tasks = next(
        rule["postUpgradeTasks"]
        for rule in config["packageRules"]
        if _PIN_SYNC_COMMAND in rule.get("postUpgradeTasks", {}).get("commands", [])
    )
    commands = tasks["commands"]
    assert commands == [
        _PIN_SYNC_COMMAND,
        "uv lock",
        _LOCK_SYNC_COMMAND,
        _BUNDLE_COMMAND,
    ]
    assert {
        "pyproject.toml",
        ".github/dependabot.yml",
        "scripts/component-image-pins.json",
        "uv.lock",
        "custom_components/ha_mcp_tools/bundle/wheels.json",
    } <= set(tasks["fileFilters"])


def _caps_rule() -> tuple[dict, dict]:
    config, _ = _configuration()
    manager = next(
        m
        for m in config["customManagers"]
        if r"/^scripts/sync_ha_image_caps\.py$/" in m["managerFilePatterns"]
    )
    rule = next(
        r
        for r in config["packageRules"]
        if r.get("matchFileNames") == ["scripts/sync_ha_image_caps.py"]
    )
    return manager, rule


@pytest.mark.parametrize("version", ["2026.12.1", "2027.1.0b0", "2027.1.0b12"])
def test_the_caps_follow_a_core_beta_as_well_as_a_stable_release(version: str) -> None:
    """Master is ready for the next stable on its release day only if the caps
    move to each beta: the manager reads a beta pin, and the rule offers betas
    (Renovate leaves pre-releases out by default)."""
    manager, rule = _caps_rule()
    script = (_ROOT / "scripts/sync_ha_image_caps.py").read_text(encoding="utf-8")
    pinned = re.sub(r'CAPS_CORE = "[^"]+"', f'CAPS_CORE = "{version}"', script)
    found = [m for p in manager["matchStrings"] if (m := re.search(_js(p), pinned))]
    assert [m["currentValue"] for m in found] == [version]
    assert rule["ignoreUnstable"] is False
    assert re.search(_js(rule["allowedVersions"].strip("/")), version)


def test_the_caps_never_follow_a_nightly_dev_build() -> None:
    _, rule = _caps_rule()
    assert not re.search(
        _js(rule["allowedVersions"].strip("/")), "2027.2.0.dev20270105"
    )


def test_the_caps_core_bump_regenerates_the_caps() -> None:
    _, rule = _caps_rule()
    tasks = rule["postUpgradeTasks"]
    assert tasks["commands"] == [_CAPS_SYNC_COMMAND, _BUNDLE_COMMAND]
    assert set(tasks["fileFilters"]) == {
        "pyproject.toml",
        ".github/dependabot.yml",
        "uv.lock",
        "custom_components/ha_mcp_tools/bundle/wheels.json",
    }
    assert "minimumReleaseAge" not in rule


def _js(pattern: str) -> str:
    """A Renovate (JavaScript) pattern in Python's syntax: named groups."""
    return pattern.replace("(?<", "(?P<")
