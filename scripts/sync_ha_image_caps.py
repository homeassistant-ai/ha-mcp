"""Cap ha-mcp's dependencies at the versions the Home Assistant image ships.

Home Assistant installs an integration's requirements with uv's eager
``--upgrade`` into the image's own site-packages, so every package ha-mcp
admits a newer version of moves, in place, under the modules Home Assistant
has already imported. With uvicorn 0.55 imported by Core's ``mcp``
integrations and 0.56 written over it, the in-process server closed every
connection without a response (#3335). Each package the image ships that Core
does not pin exactly is therefore capped at the image's version.

The image is Core ``CAPS_CORE``: the newest release, a beta while one is
out, so master is ready for the next stable on its release day. Renovate moves
``CAPS_CORE`` and runs this, which reads the versions from the image's layers
in the registry (no Docker needed) and follows the ``.dist-info`` directories
each layer adds and whites out. Everything between the markers in
``pyproject.toml`` and ``.github/dependabot.yml`` is replaced, and ``uv.lock``
is re-locked at the image's versions.

``--check-release`` fails unless ``CAPS_CORE`` is the stable Core the E2E lanes
run (a stable release must not carry a beta's caps), and when a cap is newer
than the image of the ``hacs.json`` minimum ships.

Usage:
    uv run --no-project --with packaging --with zstandard python scripts/sync_ha_image_caps.py
    uv run --no-project --with packaging --with zstandard python scripts/sync_ha_image_caps.py --check-release
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from packaging.version import Version

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_ha_constraint_alignment as checker  # type: ignore[import-not-found]
import sync_dev_integration_pins as pins  # type: ignore[import-not-found]

# renovate: datasource=docker depName=ghcr.io/home-assistant/home-assistant
CAPS_CORE = "2026.12.1"

_REPO_ROOT = Path(__file__).resolve().parents[1]
_STABLE_PIN = re.compile(
    r'^_DEFAULT_HA_TEST_IMAGE = "ghcr\.io/home-assistant/home-assistant:(?P<version>[^"]+)"$',
    re.MULTILINE,
)
_CAP = re.compile(r'^\s*"(?P<name>[A-Za-z0-9._-]+)<=(?P<version>[^";]+)', re.MULTILINE)
_MARKERS = ("# ha-image-caps:start", "# ha-image-caps:end")
_IMAGE = "home-assistant/home-assistant"
_ZSTD_LAYER = "application/vnd.oci.image.layer.v1.tar+zstd"
_REGISTRY = "https://ghcr.io"
# A layer's ``site-packages/<name>-<version>.dist-info``, or its whiteout
# (``.wh.<name>-<version>.dist-info``: the layer removed it).
_DIST_INFO = re.compile(
    r"^/usr/local/lib/python3\.\d+/site-packages/"
    r"(?P<whiteout>\.wh\.)?(?P<name>[^/]+?)-(?P<version>[^/-]+)\.dist-info(?:/|$)"
)
# An opaque whiteout hides everything the layers below put in site-packages.
_OPAQUE = re.compile(r"^/usr/local/lib/python3\.\d+/site-packages/\.wh\.\.wh\.\.opq$")
# Overrides for evaluating a requirement's marker in the Home Assistant image.
_IMAGE_ENVIRONMENT = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "os_name": "posix",
    "extra": "",
}


def _registry_json(path: str, token: str, accept: str = "") -> dict[str, Any]:
    request = urllib.request.Request(
        f"{_REGISTRY}{path}",
        headers={"Authorization": f"Bearer {token}", "Accept": accept},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload: dict[str, Any] = json.load(response)
    return payload


def _token() -> str:
    with urllib.request.urlopen(
        f"{_REGISTRY}/token?scope=repository:{_IMAGE}:pull", timeout=30
    ) as response:
        return str(json.load(response)["token"])


def _amd64_layers(version: str, token: str) -> list[str]:
    index = _registry_json(
        f"/v2/{_IMAGE}/manifests/{version}",
        token,
        "application/vnd.oci.image.index.v1+json",
    )
    amd64 = next(
        (
            m["digest"]
            for m in index["manifests"]
            if m.get("platform", {}).get("architecture") == "amd64"
        ),
        None,
    )
    if amd64 is None:
        raise SystemExit(f"ERROR: Core {version}'s image has no amd64 manifest")
    layers = _registry_json(
        f"/v2/{_IMAGE}/manifests/{amd64}",
        token,
        "application/vnd.oci.image.manifest.v1+json",
    )["layers"]
    unread = sorted({x["mediaType"] for x in layers} - {_ZSTD_LAYER})
    if unread:
        raise SystemExit(f"ERROR: Core {version}'s image has {unread} layers, not zstd")
    return [layer["digest"] for layer in layers]


def _layer_dist_infos(
    digest: str, token: str
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """The ``.dist-info`` directories one layer adds, and those it whites out."""
    # Renovate's Python is built without compression.zstd, so the command
    # supplies this package; imported only when an image is read.
    import zstandard  # type: ignore[import-not-found]

    added: dict[str, str] = {}
    removed: set[tuple[str, str]] = set()
    request = urllib.request.Request(
        f"{_REGISTRY}/v2/{_IMAGE}/blobs/{digest}",
        headers={"Authorization": f"Bearer {token}"},
    )
    with (
        urllib.request.urlopen(request, timeout=300) as response,
        zstandard.ZstdDecompressor().stream_reader(response) as raw,
        tarfile.open(fileobj=raw, mode="r|") as layer,
    ):
        for member in layer:
            if _OPAQUE.search("/" + member.name):
                raise SystemExit(f"ERROR: layer {digest} replaces all of site-packages")
            if found := layer_entry(member.name):
                whiteout, name, version = found
                if whiteout:
                    removed.add((name, version))
                else:
                    added[name] = version
    return added, removed


def layer_entry(member: str) -> tuple[bool, str, str] | None:
    """``(whiteout, package, version)`` when a layer's ``member`` is an installed
    package's ``.dist-info`` in site-packages, or its whiteout."""
    found = _DIST_INFO.search("/" + member)
    if found is None:
        return None
    return bool(found["whiteout"]), canonicalize_name(found["name"]), found["version"]


def apply_layers(
    layers: Iterable[tuple[dict[str, str], set[tuple[str, str]]]],
) -> dict[str, str]:
    """``{package: version}`` left after each layer's additions and whiteouts.

    A layer's whiteouts remove only what the layers below it installed: a
    layer that replaces a package carries both the new ``.dist-info`` and the
    old one's whiteout, in either order.
    """
    installed: dict[str, str] = {}
    for added, removed in layers:
        for name, old in removed:
            if installed.get(name) == old:
                del installed[name]
        installed.update(added)
    return installed


def image_versions(version: str) -> dict[str, str]:
    """``{package: version}`` installed in the amd64 image of Core ``version``."""
    token = _token()
    return apply_layers(
        _layer_dist_infos(digest, token) for digest in _amd64_layers(version, token)
    )


def _clause(marker: str) -> str:
    return f"({marker})" if " and " in marker or " or " in marker else marker


def _atoms(marker: str | None) -> frozenset[str]:
    """A marker split into its ``and``-ed conditions, so paths compare as sets.

    A marker with ``or`` or parentheses stays whole.
    """
    if not marker:
        return frozenset()
    if " or " in marker or "(" in marker:
        return frozenset({marker})
    return frozenset(part.strip() for part in marker.split(" and "))


def _render(paths: set[frozenset[str]]) -> str | None:
    """One marker for ``paths``, each the set of edge markers along one path.

    A path that contains another adds nothing (``a or (a and b)`` is ``a``),
    and the empty path means the package is always needed.
    """
    kept = [p for p in paths if not any(q < p for q in paths)]
    if frozenset() in kept:
        return None
    clauses = sorted(" and ".join(sorted(map(_clause, p))) for p in kept)
    if len(clauses) == 1:
        return clauses[0]
    return " or ".join(f"({c})" if " and " in c else c for c in clauses)


_Node = tuple[str, tuple[str, ...]]


def _parents(
    lock_text: str, root_markers: dict[str, set[str | None]]
) -> dict[_Node, list[tuple[_Node, str | None]]]:
    """``{(package, extras): [((parent, extras), edge marker)]}`` for the edges
    ha-mcp's runtime uses.

    Walked from ha-mcp like ``locked_runtime_versions``, a package with the
    extras an edge requests being its own node: what an optional group adds is
    needed only where something requests that extra. ha-mcp's own edges take
    the markers of its non-cap requirements (``root_markers``): uv merges a
    cap's edge into a floor's, and a cap must not keep alive or widen a
    package nothing else needs.
    """
    rows = tomllib.loads(lock_text)["package"]
    packages: dict[str, Any] = {canonicalize_name(p["name"]): p for p in rows}
    if len(packages) != len(rows):
        raise SystemExit("ERROR: uv.lock forks a package into several rows")
    root: _Node = ("ha-mcp", ())
    parents: dict[_Node, list[tuple[_Node, str | None]]] = {}
    seen = {root}
    pending = [root]
    while pending:
        parent = pending.pop()
        package = packages[parent[0]]
        edges = list(package.get("dependencies", []))
        for extra in parent[1]:
            edges += package.get("optional-dependencies", {}).get(extra, [])
        for edge in edges:
            child: _Node = (
                canonicalize_name(edge["name"]),
                tuple(edge.get("extra", ())),
            )
            markers = {edge.get("marker")}
            if parent == root:
                markers = root_markers.get(child[0], markers)
            for marker in markers:
                if (parent, marker) not in parents.setdefault(child, []):
                    parents[child].append((parent, marker))
            if markers and child not in seen:
                seen.add(child)
                pending.append(child)
    return parents


def _root_markers(lock_text: str) -> dict[str, set[str | None]]:
    """``{package: markers}`` of ha-mcp's requirements other than a cap
    (``<``/``<=``); empty for a package it requires only through a cap.

    Read from the lock's record of ha-mcp's requirements, the same source the
    walk uses, so the result does not depend on the caps block's current state.
    """
    root = next(
        p
        for p in tomllib.loads(lock_text)["package"]
        if canonicalize_name(p["name"]) == "ha-mcp"
    )
    found: dict[str, set[str | None]] = {}
    for entry in root.get("metadata", {}).get("requires-dist", []):
        markers = found.setdefault(canonicalize_name(entry["name"]), set())
        spec = SpecifierSet(entry.get("specifier", ""))
        if not spec or any(s.operator not in {"<", "<="} for s in spec):
            markers.add(entry.get("marker"))
    return found


def closure_markers(lock_text: str) -> dict[str, str | None]:
    """ha-mcp's runtime packages, each with the marker it is needed under (None: always)."""
    closure = set(checker.locked_runtime_versions(lock_text))
    parents = _parents(lock_text, _root_markers(lock_text))
    # Every package's set of paths from ha-mcp, grown until nothing changes:
    # the sets only grow and the edge markers are finite, so cycles end.
    paths: dict[_Node, set[frozenset[str]]] = {("ha-mcp", ()): {frozenset()}}
    changed = True
    while changed:
        changed = False
        for child, edges in parents.items():
            found = paths.setdefault(child, set())
            for parent, edge in edges:
                for path in list(paths.get(parent, ())):
                    longer = path | _atoms(edge)
                    if longer not in found:
                        found.add(longer)
                        changed = True
    # A package is installed wherever any of its nodes is reached.
    by_name: dict[str, set[frozenset[str]]] = {}
    for (name, _), found in paths.items():
        by_name.setdefault(name, set()).update(found)
    return {
        name: _render(by_name[name]) for name in sorted(closure) if by_name.get(name)
    }


def caps(
    closure: dict[str, str | None], shipped: dict[str, str], core_pins: set[str]
) -> dict[str, str]:
    """``{package: cap entry}`` for each runtime package the image ships that
    Core does not pin exactly."""
    return {
        name: f"{name}<={shipped[name]}"
        + (f"; {closure[name]}" if closure[name] else "")
        for name in sorted(closure)
        if name in shipped and name not in core_pins
    }


class StaleCapsError(ValueError):
    """The caps follow an older Core than the image they are checked against."""


def pyproject_caps(pyproject_text: str) -> dict[str, str]:
    """``{package: capped version}`` from the generated block."""
    start, end = (pyproject_text.index(marker) for marker in _MARKERS)
    block = pyproject_text[start:end]
    return {canonicalize_name(m["name"]): m["version"] for m in _CAP.finditer(block)}


def allowed_replacements(
    caps_core: str, image_core: str, caps: dict[str, str]
) -> dict[str, str]:
    """``{package: version}`` an eager install may move the image's copy to.

    Nothing on the Core the caps follow. On an older Core (stable while the
    caps follow a beta, or an E2E pin that has not caught up yet), a move
    either way to exactly the cap: the version the caps' image ships.
    """
    if Version(caps_core) < Version(image_core):
        raise StaleCapsError(
            f"the caps follow Core {caps_core}, older than the image under test "
            f"({image_core}): merge Renovate's CAPS_CORE update or run "
            "scripts/sync_ha_image_caps.py"
        )
    return {} if Version(caps_core) == Version(image_core) else dict(caps)


def exact_requirements(requires_dist: Iterable[str]) -> dict[str, str]:
    """``{package: version}`` a release's requirements pin exactly in the
    Linux image, extras left out."""
    found: dict[str, str] = {}
    for line in requires_dist:
        req = Requirement(line)
        if req.marker and not req.marker.evaluate(_IMAGE_ENVIRONMENT):
            continue
        for s in req.specifier:
            if s.operator in {"==", "==="} and not s.version.endswith(".*"):
                found[canonicalize_name(req.name)] = s.version
    return found


def _requires_dist(name: str, version: str) -> list[str]:
    with urllib.request.urlopen(
        f"https://pypi.org/pypi/{name}/{version}/json", timeout=30
    ) as response:
        return list(json.load(response)["info"]["requires_dist"] or [])


def core_pins(version: str) -> dict[str, str] | None:
    """``{package: version}`` Core ``version`` pins exactly; None if unreadable."""
    constraints = checker.fetch_core_file(version)
    if constraints is None:
        return None
    return {
        name: s.version
        for name, spec in checker.parse_requirement_lines(constraints).items()
        for s in spec
        if s.operator in {"==", "==="}
    }


def held_exactly(
    pinned: dict[str, str],
    closure: Iterable[str],
    requires_dist: Callable[[str, str], list[str]] = _requires_dist,
) -> set[str]:
    """Closure packages Core holds at one version: its exact pins, and what
    those releases pin exactly in turn (pydantic==2.14.4 pins
    pydantic-core==2.50.5). A cap on one can only make the install
    unresolvable."""
    names = set(closure)
    todo = [(n, v) for n, v in pinned.items() if n in names]
    held = {n for n, _ in todo}
    while todo:
        name, version = todo.pop()
        for dep, dep_version in exact_requirements(
            requires_dist(name, version)
        ).items():
            if dep in names and dep not in held:
                held.add(dep)
                todo.append((dep, dep_version))
    return held


def stable_core(root: Path = _REPO_ROOT) -> str:
    """The stable Core the E2E lanes run (``tests/test_constants.py``)."""
    text = (root / "tests" / "test_constants.py").read_text(encoding="utf-8")
    found = _STABLE_PIN.search(text)
    if found is None:
        raise SystemExit(
            "ERROR: no _DEFAULT_HA_TEST_IMAGE pin in tests/test_constants.py"
        )
    return found["version"]


def check_release(root: Path = _REPO_ROOT) -> int:
    """0 when the caps follow the stable Core; else an error naming the gap."""
    stable = stable_core(root)
    caps = pyproject_caps((root / "pyproject.toml").read_text(encoding="utf-8"))
    try:
        allowed_replacements(CAPS_CORE, stable, caps)
    except StaleCapsError as err:
        print(
            f"::error title=Stable release blocked::ha-mcp's dependency caps are stale: {err}"
        )
        return 1
    if Version(CAPS_CORE) != Version(stable):
        print(
            f"::error title=Stable release blocked::ha-mcp's dependency caps follow "
            f"Core {CAPS_CORE}, but the E2E lanes run Core {stable}. A stable release "
            "now would make Home Assistant move shared packages under the modules it "
            f"has loaded (#3335). Release once Core {Version(CAPS_CORE).base_version} "
            "is out and Renovate has moved both pins to it."
        )
        return 1
    # The release installs on every Core from the hacs.json minimum up: a cap
    # past the minimum image's version moves that package there.
    hacs = json.loads((root / "hacs.json").read_text(encoding="utf-8"))
    minimum = hacs["homeassistant"]
    if Version(minimum) <= Version(CAPS_CORE):
        shipped = image_versions(minimum)
        if "homeassistant" not in shipped:
            print(
                f"::error title=Stable release blocked::no packages found in "
                f"Core {minimum}'s image, the hacs.json minimum"
            )
            return 1
        newer = {
            name: f"{shipped[name]} -> {version}"
            for name, version in caps.items()
            if name in shipped and Version(version) > Version(shipped[name])
        }
        if newer:
            print(
                f"::error title=Stable release blocked::ha-mcp's dependency caps "
                f"admit newer versions than Core {minimum}, the hacs.json minimum, "
                f"ships: {newer}. Home Assistant would move them there under the "
                "modules it has loaded (#3335). Raise the minimum in hacs.json "
                "and MIN_EMBEDDED_HOME_ASSISTANT_VERSION to a Core that ships them."
            )
            return 1
    print(f"The dependency caps follow stable Core {stable}.")
    return 0


def _cap_and_lock(
    root: Path, version: str, shipped: dict[str, str], pinned: dict[str, str]
) -> tuple[int, dict[str, str | None]]:
    """Write the caps for uv.lock's runtime closure and re-lock at them.

    Returns the exit code and the closure, with markers, the caps were written for.
    """
    pyproject, dependabot = root / "pyproject.toml", root / ".github" / "dependabot.yml"
    closure = closure_markers((root / "uv.lock").read_text(encoding="utf-8"))
    entries = caps(closure, shipped, held_exactly(pinned, closure))
    if not entries:
        print(
            "ERROR: nothing to cap: uv.lock's runtime closure is empty", file=sys.stderr
        )
        return 1, closure
    for path, lines in (
        (pyproject, (f"{json.dumps(e)}," for e in entries.values())),
        (dependabot, (f"- dependency-name: {json.dumps(name)}" for name in entries)),
    ):
        text = pins.replace_block(path.read_text(encoding="utf-8"), lines, _MARKERS)
        path.write_text(text, encoding="utf-8", newline="\n")
    print(f"Capped {len(entries)} packages at Core {version}'s image versions.")
    # The Docker and app images install from uv.lock: hold it at the same versions.
    command = ["uv", "lock"]
    for name in entries:
        command += ["--upgrade-package", f"{name}=={shipped[name]}"]
    if subprocess.run(command, cwd=root, check=False).returncode == 0:
        return 0, closure
    if Version(version) <= Version(stable_core(root)):
        print("ERROR: uv.lock cannot take the image's versions", file=sys.stderr)
        return 1, closure
    # Ahead of the dev group's stable Core, its pins can hold a package below
    # the newer image's: lock within the caps.
    if subprocess.run(["uv", "lock"], cwd=root, check=False).returncode:
        return 1, closure
    locked = checker.locked_runtime_versions(
        (root / "uv.lock").read_text(encoding="utf-8")
    )
    below = {n: locked.get(n) for n in entries if locked.get(n) != shipped[n]}
    print(f"Locked below the cap until the dev group's Core moves: {below}")
    return 0, closure


def main(root: Path = _REPO_ROOT) -> int:
    version = CAPS_CORE
    shipped = image_versions(version)
    if "homeassistant" not in shipped:
        # The image's layout moved past the reader: writing would drop every cap.
        print(f"ERROR: no packages found in Core {version}'s image", file=sys.stderr)
        return 1
    pinned = core_pins(version)
    if pinned is None:
        return 1
    return until_settled(
        lambda: _cap_and_lock(root, version, shipped, pinned),
        lambda: closure_markers((root / "uv.lock").read_text(encoding="utf-8")),
    )


def until_settled(
    cap_and_lock: Callable[[], tuple[int, dict[str, str | None]]],
    locked_closure: Callable[[], dict[str, str | None]],
) -> int:
    """Cap and re-lock until the re-locked closure is the one the caps follow.

    A package's new version can need one the old lock lacked, or need one under
    another marker: either takes another pass.
    """
    for _ in range(3):
        code, capped = cap_and_lock()
        if code or locked_closure() == capped:
            return code
    print("ERROR: uv.lock's runtime closure kept changing", file=sys.stderr)
    return 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check-release",
        action="store_true",
        help="fail unless CAPS_CORE is the stable Core the E2E lanes run",
    )
    sys.exit(check_release() if parser.parse_args().check_release else main())
