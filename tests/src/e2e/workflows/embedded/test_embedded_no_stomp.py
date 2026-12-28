"""Installing the embedded component must preserve the image's installed packages."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name

from ..._conftest_embedded import (
    EMBEDDED_FREEZE_BEFORE,
    EMBEDDED_HA_CONSTRAINTS_COPY,
    _embedded_initialize_ok,
)

# The freeze snapshots exist only where the session Core runs the in-process
# server: the embedded testcontainer lane. Collection-time marker
# rather than a runtime skip, so the mass-skip ceiling accounts for these
# (the ``embedded_only`` gate lives in conftest's collection hook; #2245).
pytestmark = pytest.mark.embedded_only


def parse_freeze(text: str) -> dict[str, str]:
    """Parse ``pip list --format=freeze`` output into {canonical_name: version}.

    Lines without ``==`` (editable installs, direct URLs) are recorded with
    the raw remainder as the version so a change in their shape still trips
    the comparison.
    """
    packages: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, version = line.partition("==")
        packages[canonicalize_name(name.strip())] = version.strip() if sep else line
    return packages


def _parse_requirement_specs(text: str) -> dict[str, SpecifierSet]:
    """{canonical name: version specifier} from a requirements/constraints file."""
    specs: dict[str, SpecifierSet] = {}
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or line.startswith("-"):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            continue
        name = canonicalize_name(requirement.name)
        specs[name] = specs.get(name, SpecifierSet()) & requirement.specifier
    return specs


# The image's own copies of Core's integration requirements and constraints.
_IMAGE_REQUIREMENTS_ALL = "/usr/src/homeassistant/requirements_all.txt"


def _governed_specs(config_path: Path, container: Any) -> dict[str, SpecifierSet]:
    """What HA allows for each package it governs: constraints and pins combined.

    The pins come from the image under test, not from GitHub: a throttled
    fetch held this sync test for minutes, long enough for Home Assistant to
    close an async test's idle WebSocket for a missed heartbeat.
    """
    constraints_file = config_path / EMBEDDED_HA_CONSTRAINTS_COPY
    assert constraints_file.is_file(), (
        f"missing constraints copy {constraints_file} — the entrypoint could "
        "not find the image's package_constraints.txt"
    )
    specs = _parse_requirement_specs(constraints_file.read_text(encoding="utf-8"))
    result = container.get_wrapped_container().exec_run(
        ["cat", _IMAGE_REQUIREMENTS_ALL]
    )
    output = (result.output or b"").decode("utf-8", "replace")
    assert result.exit_code == 0 and output, (
        f"could not read {_IMAGE_REQUIREMENTS_ALL} in the image: {output[:300]}"
    )
    for name, pin in _parse_requirement_specs(output).items():
        specs[name] = specs.get(name, SpecifierSet()) & pin
    return specs


def assert_image_packages_kept(
    before: dict[str, str],
    after: dict[str, str],
    governed: dict[str, SpecifierSet],
    context: str,
) -> None:
    replaced = {
        name: (version, after[name])
        for name, version in before.items()
        if name in after and after[name] != version
    }
    removed = sorted(name for name in before if name not in after)
    assert not removed, (
        f"[{context}] packages present before the install are GONE after it: "
        f"{removed}. A removal is never a legitimate side effect — find the "
        "dist conflict and resolve it in pyproject.toml."
    )
    assert not replaced, (
        f"[{context}] the install replaced packages the Home Assistant image "
        f"ships: {replaced}."
    )
    # ADDED packages matter too: `replaced` is built from before.items() and
    # is blind to a governed package the install PULLS IN fresh. HA's own
    # requirement processing would add one too, within its pin or
    # constraint; a version outside them means our resolution decided it.
    added_outside = {
        name: (after[name], str(governed[name]))
        for name in set(after) - set(before)
        if name in governed
        and not governed[name].contains(after[name], prereleases=True)
    }
    assert not added_outside, (
        f"[{context}] the install ADDED packages HA governs at versions HA "
        f"does not allow: {added_outside} (version, HA's specifier)."
    )


def test_component_install_preserves_every_image_package(
    ha_container_with_fresh_config,
):
    """Check the running server after Home Assistant processed its manifest."""
    info = ha_container_with_fresh_config

    config_path = Path(info["config_path"])
    before_file = config_path / EMBEDDED_FREEZE_BEFORE
    assert before_file.is_file(), f"missing preinstall snapshot {before_file}"
    before = parse_freeze(before_file.read_text(encoding="utf-8"))
    assert before, "empty pip freeze snapshot — entrypoint capture broke"

    container = info["container"]
    result = container.get_wrapped_container().exec_run(
        ["pip", "list", "--format=freeze"]
    )
    output = (result.output or b"").decode("utf-8", "replace")
    assert result.exit_code == 0, f"in-container pip list failed: {output[:500]}"
    runtime = parse_freeze(output)
    assert _embedded_initialize_ok(info["embedded_webhook_url"]), (
        "the embedded server did not answer MCP initialize after installation"
    )
    if (config_path / "custom_components/ha_mcp_tools/bundle/server.whl").is_file():
        added = (runtime.keys() - before.keys()) & {"ha-mcp", "ha-mcp-dev"}
        assert not added, (
            f"Bundled component installed server packages publicly: {added}"
        )
    assert_image_packages_kept(
        before,
        runtime,
        _governed_specs(config_path, info["container"]),
        context="component install",
    )
