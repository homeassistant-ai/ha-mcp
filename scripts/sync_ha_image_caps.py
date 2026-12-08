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
``pyproject.toml`` and ``.github/dependabot.yml`` is replaced.

``--check-release`` fails unless ``CAPS_CORE`` is the stable Core the E2E lanes
run: a stable release must not carry a beta's caps.

Usage:
    uv run --no-project --with packaging --with zstandard python scripts/sync_ha_image_caps.py
    uv lock
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tarfile
import tomllib
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any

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
_REGISTRY = "https://ghcr.io"
# A layer's ``site-packages/<name>-<version>.dist-info``, or its whiteout
# (``.wh.<name>-<version>.dist-info``: the layer removed it).
_DIST_INFO = re.compile(
    r"^/usr/local/lib/python3\.\d+/site-packages/"
    r"(?P<whiteout>\.wh\.)?(?P<name>[^/]+?)-(?P<version>[^/-]+)\.dist-info(?:/|$)"
)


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
        m["digest"]
        for m in index["manifests"]
        if m.get("platform", {}).get("architecture") == "amd64"
    )
    manifest = _registry_json(
        f"/v2/{_IMAGE}/manifests/{amd64}",
        token,
        "application/vnd.oci.image.manifest.v1+json",
    )
    return [layer["digest"] for layer in manifest["layers"]]


def _layer_dist_infos(
    digest: str, token: str
) -> tuple[dict[str, str], set[tuple[str, str]]]:
    """The ``.dist-info`` directories one layer adds, and those it whites out."""
    # The layers are zstd, and Renovate's Python is built without
    # compression.zstd; the command supplies this package.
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
            if found := _DIST_INFO.search("/" + member.name):
                name = canonicalize_name(found["name"])
                if found["whiteout"]:
                    removed.add((name, found["version"]))
                else:
                    added[name] = found["version"]
    return added, removed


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
    """A marker's ``and``-ed parts, so one condition reads the same on every path."""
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


def _parents(
    lock_text: str, closure: set[str], caps_only: frozenset[str]
) -> dict[str, list[tuple[str, str | None]]]:
    """``{package: [(parent, edge marker)]}`` within ha-mcp's runtime closure.

    ha-mcp's own edge to a package it lists only as a cap is left out: a cap
    must not keep alive a package nothing else needs any more.
    """
    parents: dict[str, list[tuple[str, str | None]]] = {}
    for package in tomllib.loads(lock_text)["package"]:
        parent = canonicalize_name(package["name"])
        if parent != "ha-mcp" and parent not in closure:
            continue
        edges = list(package.get("dependencies", []))
        for extra in package.get("optional-dependencies", {}).values():
            edges += extra
        for edge in edges:
            child = canonicalize_name(edge["name"])
            if child in closure and not (parent == "ha-mcp" and child in caps_only):
                parents.setdefault(child, []).append((parent, edge.get("marker")))
    return parents


def _caps_only(lock_text: str) -> frozenset[str]:
    """Packages ha-mcp requires only through a cap (``<=``), never with a floor.

    Read from the lock's record of ha-mcp's requirements, the same source the
    walk uses, so the result does not depend on the caps block's current state.
    """
    root = next(
        p
        for p in tomllib.loads(lock_text)["package"]
        if canonicalize_name(p["name"]) == "ha-mcp"
    )
    specs: dict[str, list[SpecifierSet]] = {}
    for entry in root.get("metadata", {}).get("requires-dist", []):
        specs.setdefault(canonicalize_name(entry["name"]), []).append(
            SpecifierSet(entry.get("specifier", ""))
        )
    return frozenset(
        name
        for name, sets in specs.items()
        if all(spec and all(s.operator in {"<", "<="} for s in spec) for spec in sets)
    )


def closure_markers(lock_text: str) -> dict[str, str | None]:
    """ha-mcp's runtime packages, each with the marker it is needed under (None: always)."""
    closure = set(checker.locked_runtime_versions(lock_text))
    parents = _parents(lock_text, closure, _caps_only(lock_text))
    # Every package's set of paths from ha-mcp, grown until nothing changes:
    # the sets only grow and the edge markers are finite, so cycles end.
    paths: dict[str, set[frozenset[str]]] = {"ha-mcp": {frozenset()}}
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
    return {name: _render(paths[name]) for name in sorted(closure) if paths.get(name)}


def caps(
    closure: dict[str, str | None], shipped: dict[str, str], core_pins: set[str]
) -> dict[str, str]:
    """``{package: cap entry}`` for each runtime package the image ships unpinned."""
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
    caps follow a beta), only an upgrade to exactly the cap: the beta's
    version, which the stable release on that beta's release day ships with.
    """
    if Version(caps_core) < Version(image_core):
        raise StaleCapsError(
            f"the caps follow Core {caps_core}, older than the image under test "
            f"({image_core}): merge Renovate's CAPS_CORE update or run "
            "scripts/sync_ha_image_caps.py"
        )
    return {} if Version(caps_core) == Version(image_core) else dict(caps)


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
        ahead = allowed_replacements(CAPS_CORE, stable, caps)
    except StaleCapsError as err:
        print(
            f"::error title=Stable release blocked::ha-mcp's dependency caps are stale: {err}"
        )
        return 1
    if ahead or Version(CAPS_CORE) != Version(stable):
        print(
            f"::error title=Stable release blocked::ha-mcp's dependency caps follow "
            f"Core {CAPS_CORE}, but stable Core is {stable}. A stable release now "
            "would make Home Assistant move shared packages under the modules it "
            f"has loaded (#3335). Release on Core {Version(CAPS_CORE).base_version}'s release day, once "
            "Renovate has moved both pins to it."
        )
        return 1
    print(f"The dependency caps follow stable Core {stable}.")
    return 0


def main(root: Path = _REPO_ROOT) -> int:
    pyproject, dependabot = root / "pyproject.toml", root / ".github" / "dependabot.yml"
    pyproject_text = pyproject.read_text(encoding="utf-8")
    version = CAPS_CORE
    shipped = image_versions(version)
    if "homeassistant" not in shipped:
        # The image's layout moved past the reader: writing would drop every cap.
        print(f"ERROR: no packages found in Core {version}'s image", file=sys.stderr)
        return 1
    constraints = checker.fetch_core_file(version)
    if constraints is None:
        return 1
    core_pins = {
        name
        for name, spec in checker.parse_requirement_lines(constraints).items()
        if any(s.operator in {"==", "==="} for s in spec)
    }
    closure = closure_markers((root / "uv.lock").read_text(encoding="utf-8"))
    entries = caps(closure, shipped, core_pins)
    updated = {
        pyproject: pins.replace_block(
            pyproject_text, (f"{json.dumps(e)}," for e in entries.values()), _MARKERS
        ),
        dependabot: pins.replace_block(
            dependabot.read_text(encoding="utf-8"),
            (f"- dependency-name: {json.dumps(name)}" for name in entries),
            _MARKERS,
        ),
    }
    for path, text in updated.items():
        path.write_text(text, encoding="utf-8", newline="\n")
    print(f"Capped {len(entries)} packages at Core {version}'s image versions.")
    # The Docker and app images install from uv.lock: hold it at the same
    # versions. While the caps follow a beta, the dev group's stable Core can
    # pin a package below the beta's (pydantic-core through pydantic); the lock
    # then keeps what resolves within the caps.
    command = ["uv", "lock"]
    for name in entries:
        command += ["--upgrade-package", f"{name}=={shipped[name]}"]
    if subprocess.run(command, cwd=root, check=False).returncode == 0:
        return 0
    print("The lock cannot take every cap's version; re-locking within the caps.")
    return subprocess.run(["uv", "lock"], cwd=root, check=False).returncode


if __name__ == "__main__":
    sys.exit(check_release() if sys.argv[1:] == ["--check-release"] else main())
