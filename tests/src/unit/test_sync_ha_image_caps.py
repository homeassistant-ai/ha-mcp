"""ha-mcp never admits a newer version of a package than the Home Assistant image ships.

Home Assistant installs the component's ha-mcp pin with uv's eager
``--upgrade``, in place, under the modules it has already imported (#3335).
``scripts/sync_ha_image_caps.py`` caps each such package at the version the
image of Core ``CAPS_CORE`` ships; the embedded E2E no-stomp guard checks the
caps against the real image.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml
from packaging.markers import Marker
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
    assert not off, (
        f"uv.lock is off the image's versions (run scripts/sync_ha_image_caps.py): {off}"
    )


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


def test_a_cap_merged_into_a_conditional_floor_keeps_the_floor_marker() -> None:
    """uv merges ha-mcp's unconditional cap and its Linux-only floor into one
    unmarked edge; the cap must not widen the package to every platform."""
    linux = "sys_platform == 'linux'"
    lock = _lock(
        ("ha-mcp", [{"name": "idna"}]),
        ("idna", []),
        requires=[
            {"name": "idna", "specifier": "<=3.21"},
            {"name": "idna", "specifier": ">=3", "marker": linux},
        ],
    )
    assert image_caps.closure_markers(lock)["idna"] == linux


def test_a_lock_that_forks_a_package_is_refused() -> None:
    """Two rows for one name would be read as one: refuse rather than drop
    the packages only the other row needs."""
    lock = _lock(("ha-mcp", [{"name": "q"}]), ("q", []), ("q", []))
    with pytest.raises(SystemExit):
        image_caps.closure_markers(lock)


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


_ENVIRONMENTS = [
    {"sys_platform": p, "python_version": v, "python_full_version": f"{v}.0"}
    for p in ("linux", "win32", "darwin")
    for v in ("3.13", "3.14")
]


def _needed_where(marker: str | None) -> list[bool]:
    return [Marker(marker).evaluate(env) if marker else True for env in _ENVIRONMENTS]


def test_a_cap_needed_along_two_paths_holds_wherever_either_path_does() -> None:
    """A package reached through two conditional parents is needed wherever
    either path is; the joined marker must hold exactly there."""
    py314 = "python_version >= '3.14'"
    lock = _lock(
        (
            "ha-mcp",
            [
                {"name": "a", "marker": "sys_platform == 'linux'"},
                {"name": "b", "marker": py314},
            ],
        ),
        ("a", [{"name": "q"}]),
        (
            "b",
            [
                {
                    "name": "q",
                    "marker": "sys_platform == 'darwin' or sys_platform == 'win32'",
                }
            ],
        ),
        ("q", []),
    )
    expected = [
        env["sys_platform"] == "linux"
        or (env["python_version"] == "3.14" and env["sys_platform"] != "linux")
        for env in _ENVIRONMENTS
    ]
    assert _needed_where(image_caps.closure_markers(lock)["q"]) == expected


def test_a_cap_ignores_an_optional_group_nothing_requests() -> None:
    """Only the extras an edge requests are part of ha-mcp's runtime, as in
    the closure; an unrequested group listing the package must not widen its
    marker to every platform."""
    lock = """version = 1

[[package]]
name = "ha-mcp"
version = "1.0"
dependencies = [{ name = "b" }, { name = "q", marker = "sys_platform == 'win32'" }]

[[package]]
name = "b"
version = "1.0"
dependencies = []

[package.optional-dependencies]
x = [{ name = "q" }]

[[package]]
name = "q"
version = "1.0"
dependencies = []
"""
    assert image_caps.closure_markers(lock)["q"] == "sys_platform == 'win32'"


def test_a_cap_through_an_extra_holds_only_where_the_extra_is_requested() -> None:
    """Only Linux requests ``a[x]``, so what ``x`` adds is needed on Linux
    only, although ``a`` itself is always needed."""
    lock = """version = 1

[[package]]
name = "ha-mcp"
version = "1.0"
dependencies = [{ name = "a" }, { name = "b", marker = "sys_platform == 'linux'" }]

[[package]]
name = "b"
version = "1.0"
dependencies = [{ name = "a", extra = ["x"] }]

[[package]]
name = "a"
version = "1.0"
dependencies = []

[package.optional-dependencies]
x = [{ name = "q" }]

[[package]]
name = "q"
version = "1.0"
dependencies = []
"""
    markers = image_caps.closure_markers(lock)
    assert markers["a"] is None
    assert markers["q"] == "sys_platform == 'linux'"


def test_the_committed_caps_match_uv_lock() -> None:
    """A dependency change re-locks without Renovate's Core update: the
    committed caps must still name the packages uv.lock's runtime needs, each
    under the marker it is needed under."""
    closure = image_caps.closure_markers(
        (_REPO / "uv.lock").read_text(encoding="utf-8")
    )
    pyproject = (_REPO / "pyproject.toml").read_text(encoding="utf-8")
    off = {
        str(cap.name): (str(cap.marker), closure.get(canonicalize_name(cap.name), "-"))
        for cap in (Requirement(entry.strip('"')) for entry in _block(pyproject))
        if canonicalize_name(cap.name) not in closure
        or cap.marker
        != (Marker(m) if (m := closure[canonicalize_name(cap.name)]) else None)
    }
    assert not off, f"run scripts/sync_ha_image_caps.py: {off}"


@pytest.mark.parametrize(
    ("member", "found"),
    [
        (
            "usr/local/lib/python3.14/site-packages/jaraco.classes-3.4.0.dist-info/",
            (False, "jaraco-classes", "3.4.0"),
        ),
        (
            "usr/local/lib/python3.14/site-packages/typing_extensions-4.16.0.dist-info/METADATA",
            (False, "typing-extensions", "4.16.0"),
        ),
        (
            "usr/local/lib/python3.14/site-packages/.wh.uvicorn-0.55.0.dist-info",
            (True, "uvicorn", "0.55.0"),
        ),
        (
            "usr/local/lib/python3.14/site-packages/pip/_vendor/rich-14.0.0.dist-info/",
            None,
        ),
        ("usr/lib/python3.14/site-packages/six-1.17.0.dist-info/", None),
        ("usr/local/lib/python3.14/site-packages/uvicorn/__init__.py", None),
    ],
)
def test_a_layer_entry_names_an_installed_package_only_at_top_level(
    member: str, found: tuple[bool, str, str] | None
) -> None:
    """Only a top-level ``.dist-info`` in the interpreter's site-packages is an
    installed package; a vendored copy inside another package is not."""
    assert image_caps.layer_entry(member) == found


def test_packages_core_pins_or_the_image_lacks_get_no_cap() -> None:
    """Core's own constraint already holds a package it pins exactly, and a
    package the image does not ship is installed fresh, replacing nothing."""
    closure = {"uvicorn": None, "pydantic": None, "pyperclip": None}
    shipped = {"uvicorn": "0.56.0", "pydantic": "2.14.4"}
    assert image_caps.caps(closure, shipped, core_pins={"pydantic"}) == {
        "uvicorn": "uvicorn<=0.56.0"
    }


def test_what_a_core_pin_pins_exactly_is_held_too() -> None:
    """pydantic==2.14.4 pins pydantic-core==2.50.5: a pydantic-core cap below
    that only makes the install unresolvable (live on Core 2026.12.1). Extras
    and packages outside ha-mcp's closure are not followed."""
    requires = {
        ("pydantic", "2.14.4"): [
            "pydantic-core==2.50.5",
            "typing-extensions>=4.14.1",
            'email-validator==2.3.0; extra == "email"',
        ],
        ("pydantic-core", "2.50.5"): ["typing-extensions>=4.14.1"],
    }
    held = image_caps.held_exactly(
        {"pydantic": "2.14.4", "aiohttp": "3.13.0"},
        {"pydantic", "pydantic-core", "typing-extensions", "email-validator"},
        lambda name, version: requires[(name, version)],
    )
    assert held == {"pydantic", "pydantic-core"}


def test_only_a_pin_active_in_the_image_holds_a_package() -> None:
    """httpx2 pins httpcore2 off emscripten, so the Linux image holds it; a
    pin for another platform or a wildcard does not hold anything."""
    assert image_caps.exact_requirements(
        [
            'httpcore2==2.14.0; sys_platform != "emscripten"',
            'q==1.0; sys_platform == "win32"',
            "click==8.*",
        ]
    ) == {"httpcore2": "2.14.0"}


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
    (tmp_path / "hacs.json").write_text(
        '{"homeassistant": "2026.12.1"}', encoding="utf-8"
    )
    monkeypatch.setattr(image_caps, "CAPS_CORE", caps_core)
    shipped = image_caps.pyproject_caps(
        (_REPO / "pyproject.toml").read_text(encoding="utf-8")
    )
    monkeypatch.setattr(
        image_caps, "image_versions", lambda _v: {"homeassistant": "x", **shipped}
    )

    assert image_caps.check_release(tmp_path) == (1 if refused else 0)
    assert ("::error" in capsys.readouterr().out) is refused


@pytest.mark.parametrize(
    ("minimum", "minimum_ships", "refused"),
    [
        ("2026.12.0", "0.55.0", True),
        ("2026.12.0", "0.56.0", False),
        ("2026.12.1", "0.55.0", True),
    ],
    ids=[
        "minimum-core-ships-older",
        "minimum-core-ships-the-cap",
        "cap-edited-past-the-caps-core",
    ],
)
def test_a_release_is_refused_while_a_cap_is_newer_than_the_minimum_core_ships(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    minimum: str,
    minimum_ships: str,
    refused: bool,
) -> None:
    """The release installs on every Core from the hacs.json minimum up. On
    2026.12.0 (uvicorn 0.55) the 2026.12.1 caps moved uvicorn to 0.56 under
    Core's loaded MCP integrations, the #3335 failure. A minimum equal to
    CAPS_CORE is checked too."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_constants.py").write_text(
        '_DEFAULT_HA_TEST_IMAGE = "ghcr.io/home-assistant/home-assistant:2026.12.1"\n',
        encoding="utf-8",
    )
    (tmp_path / "pyproject.toml").write_text(
        '# ha-image-caps:start\n"uvicorn<=0.56.0",\n# ha-image-caps:end\n',
        encoding="utf-8",
    )
    (tmp_path / "hacs.json").write_text(
        f'{{"homeassistant": "{minimum}"}}', encoding="utf-8"
    )
    monkeypatch.setattr(image_caps, "CAPS_CORE", "2026.12.1")
    images = {minimum: {"homeassistant": minimum, "uvicorn": minimum_ships}}
    monkeypatch.setattr(image_caps, "image_versions", images.__getitem__)

    assert image_caps.check_release(tmp_path) == (1 if refused else 0)
    assert ("uvicorn" in capsys.readouterr().out) is refused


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
    (tmp_path / "hacs.json").write_text(
        '{"homeassistant": "2026.12.1"}', encoding="utf-8"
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


def test_a_marker_the_relock_changes_takes_another_pass() -> None:
    """The re-lock can keep every package but need one under another marker
    (Windows-only before, everywhere after); caps written from the old marker
    would be wrong, so the sync caps again from the new closure."""
    sequence: list[dict[str, str | None]] = [
        {"q": "sys_platform == 'win32'"},
        {"q": None},
        {"q": None},
        {"q": None},
    ]
    closures = iter(sequence)
    passes: list[dict[str, str | None]] = []

    def cap_and_lock() -> tuple[int, dict[str, str | None]]:
        passes.append(next(closures))
        return 0, passes[-1]

    def locked_closure() -> dict[str, str | None]:
        return next(closures)

    assert image_caps.until_settled(cap_and_lock, locked_closure) == 0
    assert passes == [{"q": "sys_platform == 'win32'"}, {"q": None}]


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
