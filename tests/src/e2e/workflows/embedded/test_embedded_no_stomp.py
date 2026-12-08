"""The embedded install must never replace a package the Home Assistant image ships.

Home Assistant installs the component's ``ha-mcp`` pin with uv's eager
``--upgrade`` into the image's own site-packages, so every package ha-mcp
admits a newer version of is replaced in place, under the modules Home
Assistant has already imported. With uvicorn 0.55 imported by Core's ``mcp``
integrations and 0.56 written over it, the in-process server closed every
connection without a response (#3335); an interrupted replacement can also
leave a package torn between two releases (#2135/#2146, ``websockets``).

ha-mcp therefore admits nothing newer than the image ships: Core's exact
(``==``) pins in ``package_constraints.txt`` hold those packages, and
``scripts/sync_ha_image_caps.py`` caps every other one the image ships at the
versions of Core ``CAPS_CORE``, the newest release (a beta while one is out).
The preinstall is eager, as Home Assistant's is, so a missing cap shows here as
a replaced package:

- **Replacements** of any package the image shipped fail, upgrades and
  downgrades alike. The one exception is a lane on an older Core than
  ``CAPS_CORE`` (stable while the caps follow a beta): there a move to
  exactly what that Core's image ships is expected. Caps that follow an older
  Core than the lane fail: the caps went stale.
- **Removals** are never legitimate.
- **Additions** of a package Home Assistant governs (its constraints or
  ``requirements_all.txt``) but the image does not ship are legitimate only
  within HA's pin or constraint, the version HA's own requirement processing
  would pick.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import pytest
import requests
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version
from test_constants import HA_TEST_IMAGE

from ..._conftest_embedded import (
    EMBEDDED_FREEZE_AFTER,
    EMBEDDED_FREEZE_BEFORE,
    EMBEDDED_HA_CONSTRAINTS_COPY,
)

# The freeze snapshots exist only where the entrypoint installs ha-mcp into
# the HA image: the embedded testcontainer lane. Collection-time marker
# rather than a runtime skip, so the mass-skip ceiling accounts for these
# (the ``embedded_only`` gate lives in conftest's collection hook; #2245).
pytestmark = pytest.mark.embedded_only

_REQUIREMENTS_ALL_URL = (
    "https://raw.githubusercontent.com/home-assistant/core/"
    "{version}/requirements_all.txt"
)


def _component_constant(name: str) -> str:
    """Read a string constant out of the component's const.py by source.

    Deliberately NOT an import: importing anything under
    ``custom_components.ha_mcp_tools`` runs the package __init__, which
    imports ``homeassistant`` — absent from the e2e runner's environment,
    so the import would break COLLECTION of this whole suite. Reading the
    source still fails loudly if the constant is renamed, which is the
    property an inlined literal would lose.
    """
    source = (_REPO_ROOT / "custom_components" / "ha_mcp_tools" / "const.py").read_text(
        encoding="utf-8"
    )
    match = re.search(rf'^{name} = "([^"]+)"', source, re.MULTILINE)
    assert match, f"{name} is gone from const.py — update this guard"
    return match.group(1)


_REPO_ROOT = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(_REPO_ROOT / "scripts"))

import sync_ha_image_caps as image_caps  # noqa: E402

DATA_LAST_PIP_SPEC = _component_constant("DATA_LAST_PIP_SPEC")


def _canonical(name: str) -> str:
    # pip prints the metadata name (``jaraco.classes``); the caps are keyed
    # by the normalized one (``jaraco-classes``).
    return canonicalize_name(name.strip())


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
        packages[_canonical(name)] = version.strip() if sep else line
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
        name = _canonical(requirement.name)
        specs[name] = specs.get(name, SpecifierSet()) & requirement.specifier
    return specs


# Seconds between fetch attempts, and the longest a ``Retry-After`` is obeyed.
_FETCH_WAITS = (5, 15, 30, 60)
_FETCH_WAIT_CAP = 120
# Answers that can change: GitHub throttles with 429 or 403, and 408 is a
# timeout. Any 5xx can change too.
_FETCH_AGAIN = (403, 408, 429)


def fetch_requirements_all(
    ha_version: str,
    waits: tuple[int, ...] = _FETCH_WAITS,
    wait_cap: int = _FETCH_WAIT_CAP,
) -> dict[str, SpecifierSet]:
    """Fetch the HA release's direct integration requirements (fail-closed).

    One attempt for each of ``waits`` and one more against
    raw.githubusercontent, waiting at least as long as GitHub's
    ``Retry-After`` asks (up to ``wait_cap``) when it throttles the runner.
    An answer that will not change (a 404 for a release that does not exist)
    is not asked for again; a throttled one (``_FETCH_AGAIN``), a server error
    and a lost connection are. A total failure FAILS the test rather than
    silently weakening the governed set — a guard that can quietly shrink its
    protection is worse than a loud fetch error.
    """
    url = _REQUIREMENTS_ALL_URL.format(version=ha_version)
    last_error: Exception | None = None
    for wait in (*waits, None):
        try:
            response = requests.get(url, timeout=30)
            response.raise_for_status()
            return _parse_requirement_specs(response.text)
        except requests.exceptions.RequestException as err:
            last_error = err
            status = getattr(err.response, "status_code", None)
            settled = status is not None and status not in _FETCH_AGAIN and status < 500
            if wait is None or settled:  # no backoff after the final attempt
                break
            asked = getattr(err.response, "headers", {}).get("Retry-After", "")
            longer = min(int(asked), wait_cap) if asked.isdigit() else 0
            time.sleep(max(wait, longer))
    raise AssertionError(
        f"could not fetch {url} to build the governed-package set "
        f"(last error: {last_error}); the no-stomp guard cannot run "
        "without it"
    )


def _governed_specs(config_path: Path) -> dict[str, SpecifierSet]:
    """What HA allows for each package it governs: constraints and pins combined."""
    constraints_file = config_path / EMBEDDED_HA_CONSTRAINTS_COPY
    assert constraints_file.is_file(), (
        f"missing constraints copy {constraints_file} — the entrypoint could "
        "not find the image's package_constraints.txt"
    )
    ha_version = HA_TEST_IMAGE.rsplit(":", 1)[-1]
    specs = _parse_requirement_specs(constraints_file.read_text(encoding="utf-8"))
    for name, pin in fetch_requirements_all(ha_version).items():
        specs[name] = specs.get(name, SpecifierSet()) & pin
    return specs


def _expected_replacements() -> dict[str, str]:
    """``{package: version}`` the install may move the lane's image to."""
    caps = image_caps.pyproject_caps(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    try:
        expected = image_caps.allowed_replacements(
            image_caps.CAPS_CORE, HA_TEST_IMAGE.rsplit(":", 1)[-1], caps
        )
    except image_caps.StaleCapsError as err:
        raise AssertionError(str(err)) from None
    if expected:
        # A cap can drag along a package the caps' Core pins exactly, which
        # this older Core's constraints do not hold: httpcore2 down to
        # 2.14.0 took httpx2 to Core 2026.11's pin.
        pinned = image_caps.core_pins(image_caps.CAPS_CORE)
        assert pinned is not None, f"Core {image_caps.CAPS_CORE}'s constraints"
        expected |= {_canonical(name): v for name, v in pinned.items()}
    return expected


def assert_image_packages_kept(
    before: dict[str, str],
    after: dict[str, str],
    governed: dict[str, SpecifierSet],
    context: str,
    expected: dict[str, str],
) -> None:
    changed = {
        name: (version, after[name])
        for name, version in before.items()
        if name in after and after[name] != version
    }
    moved_to_caps = {
        name: (old, new)
        for name, (old, new) in changed.items()
        if name in expected and Version(expected[name]) == Version(new)
    }
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if moved_to_caps and summary:
        # The lane runs an older Core than the caps follow (stable during a
        # beta): these are the caps' image's versions. In the run's summary,
        # since pytest drops a passing test's output.
        with open(summary, "a", encoding="utf-8") as out:
            out.write(
                f"no-stomp guard [{context}]: moved to the caps' Core: {moved_to_caps}\n"
            )
    replaced = {n: c for n, c in changed.items() if n not in moved_to_caps}
    removed = sorted(name for name in before if name not in after)
    assert not removed, (
        f"[{context}] packages present before the install are GONE after it: "
        f"{removed}. A removal is never a legitimate side effect — find the "
        "dist conflict and resolve it in pyproject.toml."
    )
    assert not replaced, (
        f"[{context}] the install replaced packages the Home Assistant image "
        f"ships: {replaced}. Home Assistant's own install would replace them "
        "in place under the modules it has loaded (#3335, #2135/#2146): run "
        "scripts/sync_ha_image_caps.py, or vendor a package ha-mcp needs "
        "newer than Home Assistant ships."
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


def test_embedded_preinstall_replaces_nothing_the_image_ships(
    ha_container_with_fresh_config,
):
    info = ha_container_with_fresh_config

    config_path = Path(info["config_path"])
    before_file = config_path / EMBEDDED_FREEZE_BEFORE
    after_file = config_path / EMBEDDED_FREEZE_AFTER
    # The entrypoint chain writes these before /init; a booted HA (which
    # the session fixture guarantees) means they must exist.
    assert before_file.is_file(), f"missing preinstall snapshot {before_file}"
    assert after_file.is_file(), f"missing postinstall snapshot {after_file}"

    before = parse_freeze(before_file.read_text(encoding="utf-8"))
    after = parse_freeze(after_file.read_text(encoding="utf-8"))
    assert before, "empty pip freeze snapshot — entrypoint capture broke"
    # The bracketed install must have actually DONE something, or the guard
    # is green while proving nothing (e.g. the install moved outside the
    # freeze bracket): the wheel adds ha-mcp itself plus its tree.
    added = set(after) - set(before)
    assert "ha-mcp" in added or "ha-mcp-dev" in added, (
        f"the preinstall added no ha-mcp distribution (added: {sorted(added)[:10]}"
        " ...) — the freeze bracket no longer surrounds the wheel install"
    )

    assert_image_packages_kept(
        before,
        after,
        _governed_specs(config_path),
        context="entrypoint preinstall",
        expected=_expected_replacements(),
    )


def test_embedded_runtime_install_replaces_nothing_the_image_ships(
    ha_container_with_fresh_config,
):
    """The RUNTIME install path is guarded too, not just the preinstall.

    The component's bring-up runs its own force-install inside the live HA
    (the path that carried the eager --upgrade bug the review caught: the
    preinstall bracket alone would have stayed green while the runtime
    install replaced HA's websockets). By the time any test runs, the
    session fixture guarantees that bring-up completed — so a live
    ``pip list`` from the container compared against the pre-install
    snapshot covers everything every install path did.
    """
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
    assert "ha-mcp" in runtime or "ha-mcp-dev" in runtime, (
        "ha-mcp missing from the live container environment — the bring-up "
        "never installed the server at all"
    )
    # POSITIVE marker that the runtime force-install actually executed.
    # Without it this guard passes vacuously whenever bring-up takes the
    # fast path or defers mutations: ha-mcp is in the live `pip list`
    # either way (the entrypoint preinstalled it), so the before/after diff
    # would be empty and the test would be green having exercised nothing.
    #
    # The marker is the STORED spec rather than the bring-up log line: HA
    # rotates home-assistant.log on every start, and the session container
    # is restarted by other tests long before this one runs, so the log is
    # not durable evidence. `last_pip_spec` is, and it is written by
    # exactly one branch — `_store_installed_spec()` runs only when the
    # stored spec DIFFERS from the target, which the fast path (entered
    # only when they are equal) can never satisfy. The conftest seeds the
    # entry with no `last_pip_spec` at all, so its presence here means the
    # component ran its own force-install inside the live HA.
    entries = json.loads(
        (config_path / ".storage" / "core.config_entries").read_text(encoding="utf-8")
    )
    server_entries = [
        entry
        for entry in entries["data"]["entries"]
        if entry.get("data", {}).get("entry_type") == "server"
    ]
    assert len(server_entries) == 1, (
        f"expected exactly one in-process server config entry, got "
        f"{len(server_entries)} — the conftest seeding changed"
    )
    assert server_entries[0]["data"].get(DATA_LAST_PIP_SPEC), (
        "the component's force-install never ran (no last_pip_spec recorded "
        "on the server config entry), so this guard exercised no runtime "
        "install — if bring-up now takes the fast path by design, this test "
        "needs a new way to reach the install path rather than being allowed "
        "to pass vacuously"
    )

    assert_image_packages_kept(
        before,
        runtime,
        _governed_specs(config_path),
        context="runtime install",
        expected=_expected_replacements(),
    )
    # The runtime install must also leave the image's packages as the
    # preinstall left them: an upgrade to a cap there and a downgrade here
    # would both pass the comparison with the image alone.
    after = parse_freeze(
        (config_path / EMBEDDED_FREEZE_AFTER).read_text(encoding="utf-8")
    )
    moved_since_preinstall = {
        name: (after[name], runtime.get(name))
        for name in before
        if name in after and runtime.get(name) != after[name]
    }
    assert not moved_since_preinstall, (
        "[runtime install] the component's install changed image packages the "
        f"preinstall had settled: {moved_since_preinstall}"
    )
