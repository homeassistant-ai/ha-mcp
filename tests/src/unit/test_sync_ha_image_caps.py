"""ha-mcp never admits a newer version of a package than the Home Assistant image ships.

Home Assistant installs the component's ha-mcp pin with uv's eager
``--upgrade``, in place, under the modules it has already imported (#3335).
``scripts/sync_ha_image_caps.py`` caps each such package at the stable image's
version; the embedded E2E no-stomp guard checks the caps against the real
image.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

import check_ha_constraint_alignment as checker
import sync_ha_image_caps as image_caps

_REPO = Path(__file__).resolve().parents[3]


def _block(text: str) -> list[str]:
    match = re.search(
        r"# ha-image-caps:start\n(.*?)\n\s*# ha-image-caps:end", text, re.DOTALL
    )
    assert match, "the ha-image-caps markers are gone"
    return [line.strip().strip(",") for line in match.group(1).splitlines()]


def _lock(*packages: tuple[str, list[dict[str, str]]]) -> str:
    blocks = []
    for name, edges in packages:
        deps = ", ".join(
            "{ " + ", ".join(f'{key} = "{value}"' for key, value in edge.items()) + " }"
            for edge in edges
        )
        blocks.append(
            f'[[package]]\nname = "{name}"\nversion = "1.0"\ndependencies = [{deps}]\n'
        )
    return "version = 1\n\n" + "\n".join(blocks)


def test_the_docker_and_app_installs_run_the_versions_the_image_ships() -> None:
    """uv.lock holds each capped package at its cap, the image's own version.

    The Docker and app images install from the lock; a lock below the cap
    would run an older release than the embedded install does.
    """
    pyproject = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
    locked = checker.locked_runtime_versions(
        (_REPO / "uv.lock").read_text(encoding="utf-8")
    )
    caps = [Requirement(entry.strip('"')) for entry in _block(pyproject)]
    assert caps, "no packages are capped"
    off = {
        cap.name: (locked.get(canonicalize_name(cap.name)), str(cap.specifier))
        for cap in caps
        if locked.get(canonicalize_name(cap.name)) != next(iter(cap.specifier)).version
    }
    assert not off, f"uv.lock is off the image's versions: {off}"


def test_dependabot_leaves_every_capped_package_to_the_core_bump() -> None:
    pyproject = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
    dependabot = (_REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    capped = {Requirement(entry.strip('"')).name for entry in _block(pyproject)}
    ignored = {line.split(":", 1)[1].strip().strip('"') for line in _block(dependabot)}
    assert capped == ignored


def test_a_cap_applies_only_where_its_package_is_needed() -> None:
    """A Linux-only dependency's own dependency is capped on Linux only;
    an unconditional cap would add the package everywhere else."""
    lock = _lock(
        ("ha-mcp", [{"name": "keyring"}]),
        ("keyring", [{"name": "secretstorage", "marker": "sys_platform == 'linux'"}]),
        ("secretstorage", [{"name": "jeepney"}]),
        ("jeepney", []),
    )
    markers = image_caps.closure_markers(lock)
    assert markers["keyring"] is None
    assert markers["jeepney"] == "sys_platform == 'linux'"


def test_a_cap_marker_is_the_same_whichever_way_the_lock_is_walked() -> None:
    """Renovate's regenerated caps must equal the committed ones: a package
    needed on Windows directly and through a conditional parent is needed
    on Windows, whatever order the parents are read in."""
    win = "sys_platform == 'win32'"
    roots = [
        {"name": "click", "marker": "sys_platform != 'emscripten'"},
        {"name": "colorama", "marker": win},
    ]
    for order in (roots, roots[::-1]):
        lock = _lock(
            ("colorama", []),
            ("click", [{"name": "colorama", "marker": win}]),
            ("ha-mcp", order),
        )
        assert image_caps.closure_markers(lock)["colorama"] == win


def test_packages_core_pins_or_the_image_lacks_get_no_cap() -> None:
    """Core's own constraint already holds a package it pins exactly, and a
    package the image does not ship is installed fresh, replacing nothing."""
    closure = {"uvicorn": None, "pydantic": None, "pyperclip": None}
    shipped = {"uvicorn": "0.56.0", "pydantic": "2.14.4"}
    assert image_caps.caps(closure, shipped, core_pins={"pydantic"}) == {
        "uvicorn": "uvicorn<=0.56.0"
    }


def test_a_package_the_image_build_replaces_keeps_its_final_version() -> None:
    """The image's own requirements_all layer replaces some packages the layer
    below installed (Core 2026.12.1: multidict 7.2.1 -> 6.9.1), and writes the
    new dist-info before the old one's whiteout."""
    layers = [
        ({"multidict": "7.2.1", "uvicorn": "0.56.0"}, set()),
        ({"multidict": "6.9.1"}, {("multidict", "7.2.1")}),
        ({}, {("uvicorn", "0.56.0")}),
    ]
    assert image_caps.apply_layers(layers) == {"multidict": "6.9.1"}
