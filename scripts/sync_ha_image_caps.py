"""Cap ha-mcp's dependencies at the versions the stable Home Assistant image ships.

Home Assistant installs an integration's requirements with uv's eager
``--upgrade`` into the image's own site-packages, so every package ha-mcp
admits a newer version of moves, in place, under the modules Home Assistant
has already imported. With uvicorn 0.55 imported by Core's ``mcp``
integrations and 0.56 written over it, the in-process server closed every
connection without a response (#3335). Each package the image ships that Core
does not pin exactly is therefore capped at the image's version.

The versions are read from the image itself: its layers, in order, from the
registry (no Docker needed), and the ``.dist-info`` directories they add to and
remove from site-packages. Renovate runs this after it bumps the dev group's
Core and before ``uv lock``. Everything between the markers in
``pyproject.toml`` and ``.github/dependabot.yml`` is replaced.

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

from packaging.utils import canonicalize_name

sys.path.insert(0, str(Path(__file__).resolve().parent))

import check_ha_constraint_alignment as checker  # type: ignore[import-not-found]
import sync_dev_integration_pins as pins  # type: ignore[import-not-found]

_REPO_ROOT = Path(__file__).resolve().parents[1]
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
    lock_text: str, closure: set[str]
) -> dict[str, list[tuple[str, str | None]]]:
    """``{package: [(parent, edge marker)]}`` within ha-mcp's runtime closure."""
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
            if child in closure:
                parents.setdefault(child, []).append((parent, edge.get("marker")))
    return parents


def closure_markers(lock_text: str) -> dict[str, str | None]:
    """ha-mcp's runtime packages, each with the marker it is needed under (None: always)."""
    closure = set(checker.locked_runtime_versions(lock_text))
    parents = _parents(lock_text, closure)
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
    return {name: _render(paths.get(name, {frozenset()})) for name in sorted(closure)}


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


def main(root: Path = _REPO_ROOT) -> int:
    pyproject, dependabot = root / "pyproject.toml", root / ".github" / "dependabot.yml"
    pyproject_text = pyproject.read_text(encoding="utf-8")
    version = checker.dev_group_core_version(pyproject_text)
    constraints = checker.fetch_core_file(version)
    if constraints is None:
        return 1
    core_pins = {
        name
        for name, spec in checker.parse_requirement_lines(constraints).items()
        if any(s.operator in {"==", "==="} for s in spec)
    }
    closure = closure_markers((root / "uv.lock").read_text(encoding="utf-8"))
    shipped = image_versions(version)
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
    # The Docker and app images install from uv.lock: hold it at the same versions.
    command = ["uv", "lock"]
    for name in entries:
        command += ["--upgrade-package", f"{name}=={shipped[name]}"]
    return subprocess.run(command, cwd=root, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
