"""Walk the bundled server's installed requirement graph (sent into the container).

Starts at the private ``ha-mcp`` distribution and follows each ``Requires-Dist``
to the private copy when the bundle has one, otherwise to the distribution the
image installed, and reports every requirement the installed version does not
satisfy. It reads metadata only. The extras and packages only the standalone
server uses come from ``scripts/bundle_requirements.py``.
"""

from collections import deque
from importlib.metadata import Distribution, distributions

from packaging.markers import Marker, UndefinedComparison, UndefinedEnvironmentName
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version


def unsatisfied_requirements(
    root_dist: str,
    private_path: list[str],
    standalone_extras: dict[str, frozenset[str]],
    standalone_packages: frozenset[str],
) -> list[dict[str, str | None]]:
    """Every requirement reachable from ``root_dist`` that is not satisfied."""
    shared = _installed(None)
    private = _installed(private_path)
    root = canonicalize_name(root_dist)
    if root not in private and root not in shared:
        return [{"package": root, "installed": None, "requirement": root_dist}]
    found: dict[tuple[str, str | None, str, str], None] = {}
    visited: set[tuple[str, frozenset[str], bool]] = set()
    queue = deque([(root, frozenset[str](), root in private)])
    while queue:
        node = queue.popleft()
        if node in visited:
            continue
        visited.add(node)
        name, extras, is_private = node
        dist = (private if is_private else shared)[name]
        declared_by = f"{name} {_version(dist)}"
        for requirement in _applicable(dist, extras):
            child = canonicalize_name(requirement.name)
            if is_private and name == "ha-mcp" and child in standalone_packages:
                continue
            child_is_private = is_private and child in private
            child_dist = (private if child_is_private else shared).get(child)
            if child_dist is None:
                found[(child, None, str(requirement), declared_by)] = None
                continue
            version = _version(child_dist)
            if version is not None and not _satisfies(child_dist, requirement, version):
                found[(child, version, str(requirement), declared_by)] = None
            active: frozenset[str] = frozenset(
                canonicalize_name(extra) for extra in requirement.extras
            )
            if is_private and name == root == "ha-mcp":
                active -= standalone_extras.get(child, frozenset())
            queue.append((child, active, child_is_private))
    return [
        {"package": p, "installed": i, "requirement": r, "required_by": b}
        for p, i, r, b in sorted(found)
    ]


def _installed(path: list[str] | None) -> dict[str, Distribution]:
    """First distribution of each name on ``path``, as the import system finds it."""
    scan = distributions() if path is None else distributions(path=path)
    found: dict[str, Distribution] = {}
    for dist in scan:
        if name := dist.metadata["Name"]:
            found.setdefault(canonicalize_name(name), dist)
    return found


def _applicable(dist: Distribution, extras: frozenset[str]):
    for raw in dist.requires or []:
        try:
            requirement = Requirement(raw)
        except InvalidRequirement:
            continue
        if _marker_applies(requirement.marker, extras):
            yield requirement


def _marker_applies(marker: Marker | None, extras: frozenset[str]) -> bool:
    if marker is None:
        return True
    for extra in sorted(extras) or [""]:
        try:
            if marker.evaluate({"extra": extra}):
                return True
        except UndefinedComparison, UndefinedEnvironmentName:
            return True
    return False


def _satisfies(dist: Distribution, requirement: Requirement, version: str) -> bool:
    if requirement.url is not None:
        # An index install has no PEP 610 record of the URL it came from.
        return dist.read_text("direct_url.json") is not None
    try:
        Version(version)
    except InvalidVersion:
        return True
    return bool(requirement.specifier.contains(version, prereleases=True))


def _version(dist: Distribution) -> str | None:
    version = dist.version
    return version if isinstance(version, str) and version else None
