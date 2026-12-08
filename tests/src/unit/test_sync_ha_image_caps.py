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

import pytest
import yaml
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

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


def _inline(entries: list[dict[str, str]]) -> str:
    return ", ".join(
        "{ " + ", ".join(f'{key} = "{value}"' for key, value in e.items()) + " }"
        for e in entries
    )


def _lock(
    *packages: tuple[str, list[dict[str, str]]],
    requires: list[dict[str, str]] | None = None,
) -> str:
    blocks = []
    for name, edges in packages:
        blocks.append(
            f'[[package]]\nname = "{name}"\nversion = "1.0"\n'
            f"dependencies = [{_inline(edges)}]\n"
        )
        if name == "ha-mcp" and requires:
            blocks.append(
                f"[package.metadata]\nrequires-dist = [{_inline(requires)}]\n"
            )
    return "version = 1\n\n" + "\n".join(blocks)


def test_the_docker_and_app_installs_run_the_versions_the_image_ships() -> None:
    """uv.lock holds each capped package at its cap, the image's own version.

    The Docker and app images install from the lock. While the caps follow a
    beta, the dev group's stable Core can hold a package below the beta's
    version, so the lock only has to stay within the caps then.
    """
    pyproject = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
    locked = checker.locked_runtime_versions(
        (_REPO / "uv.lock").read_text(encoding="utf-8")
    )
    caps = [Requirement(entry.strip('"')) for entry in _block(pyproject)]
    assert caps, "no packages are capped"
    on_stable = Version(image_caps.CAPS_CORE) == Version(image_caps.stable_core())
    off = {
        cap.name: (locked.get(canonicalize_name(cap.name)), str(cap.specifier))
        for cap in caps
        if not (
            locked.get(canonicalize_name(cap.name)) == next(iter(cap.specifier)).version
            if on_stable
            else cap.specifier.contains(locked.get(canonicalize_name(cap.name), "0"))
        )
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


_CAPS = {"uvicorn": "0.57.0", "click": "8.1.8"}


def test_on_the_core_the_caps_follow_no_image_package_may_move() -> None:
    assert image_caps.allowed_replacements("2027.1.0b2", "2027.1.0b2", _CAPS) == {}


def test_on_stable_while_the_caps_follow_a_beta_only_the_caps_are_expected() -> None:
    """Master is ready for the beta, so on the stable lane the eager install
    moves the image's copies up to the beta's versions, and nowhere else."""
    assert image_caps.allowed_replacements("2027.1.0b2", "2026.12.1", _CAPS) == _CAPS


def test_caps_older_than_the_image_under_test_are_stale() -> None:
    """A Renovate update of CAPS_CORE left unmerged must not go unnoticed."""
    with pytest.raises(image_caps.StaleCapsError, match="older than the image"):
        image_caps.allowed_replacements("2026.12.1", "2027.1.0", _CAPS)


@pytest.mark.parametrize(
    ("caps_core", "refused"),
    [("2026.12.1", False), ("2027.1.0b2", True), ("2026.11.3", True)],
    ids=["caps-follow-stable", "caps-follow-a-beta", "caps-stale"],
)
def test_a_stable_release_waits_until_the_caps_follow_stable_core(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caps_core: str,
    refused: bool,
) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        (_REPO / "pyproject.toml").read_text(encoding="utf-8"), encoding="utf-8"
    )
    (tmp_path / "tests" / "test_constants.py").write_text(
        '_DEFAULT_HA_TEST_IMAGE = "ghcr.io/home-assistant/home-assistant:2026.12.1"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(image_caps, "CAPS_CORE", caps_core)

    assert image_caps.check_release(tmp_path) == (1 if refused else 0)
    assert ("::error" in capsys.readouterr().out) is refused


def test_the_release_check_reads_the_core_the_e2e_lanes_run() -> None:
    workflow = yaml.safe_load(
        (_REPO / ".github" / "workflows" / "e2e-tests.yml").read_text(encoding="utf-8")
    )
    assert (
        image_caps.stable_core() == workflow["env"]["HA_IMAGE_GHCR"].rsplit(":", 1)[-1]
    )


def test_a_release_is_refused_while_the_caps_follow_a_beta_even_with_no_caps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verdict rests on the Core versions, not on whether caps exist."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_constants.py").write_text(
        '_DEFAULT_HA_TEST_IMAGE = "ghcr.io/home-assistant/home-assistant:2026.12.1"\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        "# ha-image-caps:start\n# ha-image-caps:end\n", encoding="utf-8"
    )
    monkeypatch.setattr(image_caps, "CAPS_CORE", "2027.1.0b0")
    assert image_caps.check_release(tmp_path) == 1


def test_a_scan_that_finds_no_image_packages_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A layer layout the reader no longer understands must not commit a
    caps block emptied of every cap (that would bring #3335 back)."""
    for name in ("pyproject.toml", "uv.lock"):
        (tmp_path / name).write_text(
            (_REPO / name).read_text(encoding="utf-8"), encoding="utf-8"
        )
    (tmp_path / ".github").mkdir()
    dependabot = (_REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    (tmp_path / ".github" / "dependabot.yml").write_text(dependabot, encoding="utf-8")
    before = (tmp_path / "pyproject.toml").read_text(encoding="utf-8")
    monkeypatch.setattr(image_caps, "image_versions", lambda _version: {})

    assert image_caps.main(tmp_path) == 1
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == before


def test_a_cap_does_not_keep_alive_a_package_nothing_needs_any_more() -> None:
    """The caps are requirements in uv.lock too; after a dependency drops a
    package, its cap alone must not keep it in the next sync."""
    lock = _lock(
        ("ha-mcp", [{"name": "jeepney"}, {"name": "uvicorn"}]),
        ("jeepney", []),
        ("uvicorn", []),
        requires=[
            {"name": "jeepney", "specifier": "<=0.9.0"},
            {"name": "uvicorn", "specifier": ">=0.35"},
            {"name": "uvicorn", "specifier": "<=0.56.0"},
        ],
    )
    assert set(image_caps.closure_markers(lock)) == {"uvicorn"}
