"""Check ha-mcp's dependencies and locked runtime closure against HA core's pins.

The embedded server shares its unbundled dependencies with Home Assistant.
The standalone and app installs should work with those same versions.

Two rules, applied to every ``[project.dependencies]`` entry whose canonical
name appears in ``homeassistant/package_constraints.txt`` of the HA version
under test (the same version the e2e lanes run against — renovate keeps it
current, so drift on either side fails the very PR that introduces it):

1. HA pins the package exactly (``==V``): our specifier must admit ``V``
   and be a floor only. The embedded server uses HA's copy and ``uv.lock``
   follows HA's pin (rule 3), so a ceiling, pin or exclusion of our own only blocks
   the Core update that moves ``V`` past it (#3418). A clause a vendored
   wheel declares (``_vendor/*/REQUIRES.txt``) is that wheel's limit and stays.
2. HA constrains it loosely (floor/range): our specifier must NOT be a lone
   exact pin, which would demand a version the image may not ship
   (websockets, #2146).
   This rule is SHAPE-only by necessity: constraints files don't say which
   version an image actually ships, so a range that still excludes the
   shipped version passes here. The value-level backstop is the embedded
   e2e no-stomp guard, which diffs the image's packages before and after.

With ``--lock uv.lock`` a third rule applies, for the Core version the dev
group and the e2e image share:

3. Every package ha-mcp needs at runtime (its dependency closure in the
   lock, dev-only tools excluded) that HA pins exactly is locked at exactly
   that version. The Docker and app images install from ``uv.lock`` while
   the embedded install keeps Core's versions, so a difference here is a
   difference between the two installs. ``homeassistant`` in the dev group
   makes ``uv lock`` take Core's own requirement pins; a package Core pins
   only in ``package_constraints.txt`` (pydantic, httpx) is moved by
   ``--sync-lock``, which Renovate runs after it bumps the dev group's Core.

The embedded E2E lanes also check that installing the component preserves every
package the official image shipped.

Scope limit worth knowing: rules 1-2 read ``[project.dependencies]`` only;
rule 3 covers the transitive packages HA pins exactly, for the image's Core
only. Transitive packages at the hacs.json minimum are unchecked; rules 1-2
cover its direct dependencies.

Usage:
    python scripts/check_ha_constraint_alignment.py --ha-version 2026.7.4
    python scripts/check_ha_constraint_alignment.py --ha-version 2026.11.0 --lock uv.lock
    python scripts/check_ha_constraint_alignment.py --constraints-file c.txt
    python scripts/check_ha_constraint_alignment.py --sync-lock
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import InvalidRequirement, Requirement
from packaging.specifiers import SpecifierSet
from packaging.utils import NormalizedName, canonicalize_name
from packaging.version import Version

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CORE_FILE_URL = (
    "https://raw.githubusercontent.com/home-assistant/core/{version}/{path}"
)
_CONSTRAINTS_PATH = "homeassistant/package_constraints.txt"
# Worst-case cost of one fetch (about 40 s) is bounded well inside the CI
# job's own timeout, so a slow-but-not-dead network still reaches the distinct
# unreachable exit instead of being killed by the runner (which would read as
# an infra flake). A caller that fetches several files multiplies it.
_FETCH_ATTEMPTS = 3
_FETCH_TIMEOUT_SECONDS = 10
_FETCH_BACKOFF_SECONDS = 3
# Exit code reserved for "HA's constraints file was unreachable" — the ONLY
# condition CI is allowed to fail open on. Deliberately not 2: argparse exits
# 2 on any usage error and uv exits 2 on its own failures, so a fail-open
# keyed on 2 would silently swallow a mistyped flag or a broken runner and
# leave the gate green while checking nothing.
EXIT_CONSTRAINTS_UNREACHABLE = 78
# 4xx codes that are an outage, not a mistake: 408 Request Timeout and 429
# Too Many Requests (raw.githubusercontent throttles shared CI runners).
_TRANSIENT_HTTP_CODES = frozenset({408, 429})


def parse_requirement_lines(text: str) -> dict[str, SpecifierSet]:
    """Parse requirement/constraint lines into {canonical_name: specifier_set}.

    Comments, blank lines, and pip directives are skipped; so is any line
    ``packaging`` cannot parse as a requirement (the constraints file also
    carries a few pip-internal knobs).
    """
    constraints: dict[str, SpecifierSet] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "-")):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            continue
        # HA's constraints can be marker-split (e.g. grpcio pinned
        # differently per python_version); keep only the clauses that apply
        # to the interpreter running this check. That interpreter is not
        # guaranteed to be the image's, so a dropped clause is announced
        # rather than silently discarded — HA's constraints file carries no
        # marker lines today, and this makes it visible the day one appears
        # on a dependency we share.
        if requirement.marker is not None and not requirement.marker.evaluate():
            print(
                f"note: skipping {requirement.name} constraint that does not "
                f"apply to this interpreter (marker: {requirement.marker}); "
                "verify against the HA image's Python if this is a shared "
                "dependency",
                file=sys.stderr,
            )
            continue
        name = canonicalize_name(requirement.name)
        if name in constraints:
            # Duplicate applicable entries combine (both must hold) instead
            # of last-one-wins silently dropping a clause.
            constraints[name] = constraints[name] & requirement.specifier
        else:
            constraints[name] = requirement.specifier
    return constraints


def direct_dependencies(pyproject_text: str) -> list[Requirement]:
    """Return ``[project.dependencies]`` parsed as packaging Requirements."""
    project = tomllib.loads(pyproject_text)["project"]
    return [Requirement(dep) for dep in project["dependencies"]]


def _lone_exact_pin(specifier_set: SpecifierSet) -> str | None:
    """Return the pinned version when the set is a single ``==``/``===`` clause."""
    specifiers = list(specifier_set)
    if len(specifiers) == 1 and specifiers[0].operator in ("==", "==="):
        return specifiers[0].version
    return None


def _beyond_a_floor(specifier_set: SpecifierSet) -> list[str]:
    """Return the clauses that cap, pin or exclude a version instead of flooring it."""
    return sorted(
        str(specifier)
        for specifier in specifier_set
        if specifier.operator not in (">=", ">")
    )


def vendored_clauses(vendor_root: Path) -> dict[str, set[str]]:
    """Return the version clauses the vendored wheels' REQUIRES.txt declare."""
    clauses: dict[str, set[str]] = {}
    for path in sorted(vendor_root.glob("*/REQUIRES.txt")):
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                requirement = Requirement(line)
            except InvalidRequirement:
                continue
            clauses.setdefault(canonicalize_name(requirement.name), set()).update(
                str(specifier) for specifier in requirement.specifier
            )
    return clauses


def check_alignment(
    dependencies: list[Requirement],
    ha_constraints: dict[str, SpecifierSet],
    vendored: dict[str, set[str]] | None = None,
) -> list[str]:
    """Return one violation message per dependency breaking rules 1-2."""
    vendored = vendored or {}
    violations: list[str] = []
    for dependency in dependencies:
        name = canonicalize_name(dependency.name)
        ha_specifier = ha_constraints.get(name)
        if ha_specifier is None:
            continue
        ha_pin = _lone_exact_pin(ha_specifier)
        if ha_pin is not None:
            if not dependency.specifier.contains(ha_pin, prereleases=True):
                violations.append(
                    f"{name}: HA pins {name}=={ha_pin} but ha-mcp requires "
                    f"'{dependency.specifier}', which excludes it. The "
                    "embedded server runs on HA's copy — realign the ha-mcp "
                    "spec to admit HA's pin."
                )
            elif capped := [
                clause
                for clause in _beyond_a_floor(dependency.specifier)
                if clause not in vendored.get(name, ())
            ]:
                violations.append(
                    f"{name}: HA pins {name}=={ha_pin} and uv.lock follows "
                    f"that pin, so {', '.join(capped)} in ha-mcp's "
                    f"'{dependency.specifier}' only blocks the Core update "
                    "that moves it. Keep the floor and drop the rest."
                )
        elif _lone_exact_pin(dependency.specifier) is not None:
            violations.append(
                f"{name}: HA constrains it loosely ('{ha_specifier}') but "
                f"ha-mcp pins '{dependency.specifier}' exactly. An exact pin "
                "over a loose HA constraint forces pip to replace the "
                "image-shipped copy in place — the #2135/#2146 torn-install "
                "window. Use a range that admits HA's shipped versions."
            )
    return violations


def locked_runtime_versions(
    lock_text: str,
    root: str = "ha-mcp",
    *,
    environment: dict[str, str] | None = None,
    exclude_root_extras: dict[str, frozenset[str]] | None = None,
    exclude_root_packages: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """Return ``{canonical_name: version}`` for ``root``'s runtime closure in a uv.lock.

    Follows ``dependencies`` and the optional-dependency groups named by a
    dependency's ``extra``. The embedded profile can omit extras on the root's
    direct edges. Other dependents can still activate those same extras.
    """
    packages = {
        canonicalize_name(package["name"]): package
        for package in tomllib.loads(lock_text)["package"]
    }
    versions: dict[str, str] = {}
    seen: set[tuple[NormalizedName, tuple[str, ...]]] = set()
    pending: list[tuple[NormalizedName, tuple[str, ...]]] = [
        (canonicalize_name(root), ())
    ]
    while pending:
        name, extras = pending.pop()
        package = packages[name]
        edges = list(package.get("dependencies", []))
        for extra in extras:
            edges += package.get("optional-dependencies", {}).get(extra, [])
        for edge in edges:
            if environment is not None and (marker := edge.get("marker")):
                if not Marker(marker).evaluate(environment):
                    continue
            child = canonicalize_name(edge["name"])
            if name == root and child in exclude_root_packages:
                continue
            active = tuple(edge.get("extra", ()))
            if name == root and exclude_root_extras and child in exclude_root_extras:
                active = tuple(e for e in active if e not in exclude_root_extras[child])
            node = (child, active)
            if node in seen:
                continue
            seen.add(node)
            versions[node[0]] = packages[node[0]]["version"]
            pending.append(node)
    return versions


def lock_pin_mismatches(
    locked: dict[str, str], ha_constraints: dict[str, SpecifierSet]
) -> dict[str, str]:
    """Return ``{name: ha_pin}`` for locked runtime packages off HA's exact pin."""
    mismatches: dict[str, str] = {}
    for name, version in sorted(locked.items()):
        ha_pin = _lone_exact_pin(ha_constraints.get(name, SpecifierSet()))
        if ha_pin is not None and Version(version) != Version(ha_pin):
            mismatches[name] = ha_pin
    return mismatches


def check_lock_alignment(
    locked: dict[str, str], ha_constraints: dict[str, SpecifierSet]
) -> list[str]:
    """Return one violation per locked runtime package off HA's exact pin."""
    return [
        f"{name}: uv.lock has {locked[name]} but HA pins {name}=={ha_pin}. "
        "The Docker and app images would run a different version than the "
        "embedded install; run 'python scripts/check_ha_constraint_alignment.py "
        "--sync-lock'."
        for name, ha_pin in lock_pin_mismatches(locked, ha_constraints).items()
    ]


def sync_lock(lock: Path, ha_constraints: dict[str, SpecifierSet]) -> int:
    """Re-lock every runtime package that is off HA's exact pin onto it."""
    mismatches = lock_pin_mismatches(
        locked_runtime_versions(lock.read_text(encoding="utf-8")), ha_constraints
    )
    if not mismatches:
        print("uv.lock already holds HA's pins.")
        return 0
    command = ["uv", "lock"]
    for name, pin in mismatches.items():
        command += ["--upgrade-package", f"{name}=={pin}"]
    print("Running:", " ".join(command))
    try:
        subprocess.run(command, check=True, cwd=lock.parent)
    except (OSError, subprocess.CalledProcessError) as err:
        print(f"ERROR: {' '.join(command)} failed: {err}", file=sys.stderr)
        return 2
    remaining = check_lock_alignment(
        locked_runtime_versions(lock.read_text(encoding="utf-8")), ha_constraints
    )
    for violation in remaining:
        print(f"VIOLATION: {violation}", file=sys.stderr)
    return 1 if remaining else 0


def dev_group_core_version(pyproject_text: str) -> str:
    """Return the Core version the dev group pins (``homeassistant==X``)."""
    for entry in tomllib.loads(pyproject_text)["dependency-groups"]["dev"]:
        if not isinstance(entry, str):
            continue
        requirement = Requirement(entry)
        if canonicalize_name(requirement.name) != "homeassistant":
            continue
        pin = _lone_exact_pin(requirement.specifier)
        if pin is not None:
            return pin
    raise SystemExit("ERROR: the dev group does not pin homeassistant==<version>")


def fetch_core_file(ha_version: str, path: str = _CONSTRAINTS_PATH) -> str | None:
    """Fetch ``path`` from HA core at the ``ha_version`` tag, retrying transient failures.

    Returns None after three failed attempts; the constraints check then exits
    :data:`EXIT_CONSTRAINTS_UNREACHABLE`, the one code CI fails open on —
    distinct from a real violation (1) and from every other exit 2 in this
    script, so a network blip is never mistaken for drift and a permanent
    error is never mistaken for a blip. The integration pin sync returns 1.

    A 4xx is permanent, not transient: it means the file moved or the
    version ref does not exist. Those exit 1 immediately.
    """
    url = _CORE_FILE_URL.format(version=ha_version, path=path)
    last_error: Exception | None = None
    for attempt in range(_FETCH_ATTEMPTS):
        try:
            with urllib.request.urlopen(
                url, timeout=_FETCH_TIMEOUT_SECONDS
            ) as response:
                payload: bytes = response.read()
            return payload.decode("utf-8")
        except urllib.error.HTTPError as err:
            # Most 4xx are PERMANENT — a moved/renamed file or a ref that
            # does not exist. Retrying cannot fix those, and returning the
            # network sentinel would let CI's fail-open branch swallow them
            # forever, so exit 1 here.
            #
            # 408/429 are the exceptions: raw.githubusercontent rate-limits
            # shared CI runners, and treating that as permanent would fail
            # PRs for someone else's throttle — exactly what the sentinel
            # exists to avoid. They stay on the retry-then-sentinel path.
            if 400 <= err.code < 500 and err.code not in _TRANSIENT_HTTP_CODES:
                print(
                    f"ERROR: {url} returned HTTP {err.code} — the file moved "
                    "or the version ref does not exist",
                    file=sys.stderr,
                )
                raise SystemExit(1) from err
            last_error = err
        except (urllib.error.URLError, OSError) as err:
            last_error = err
        if attempt < _FETCH_ATTEMPTS - 1:
            # No sleep after the final attempt — it would only push the
            # worst case past the job's own timeout, turning the clean
            # fail-open exit into an opaque runner kill.
            time.sleep(_FETCH_BACKOFF_SECONDS * (attempt + 1))
    print(f"ERROR: could not fetch {url}: {last_error}", file=sys.stderr)
    return None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--sync-lock",
        action="store_true",
        help="Re-lock uv.lock onto the exact pins of the Core version the dev "
        "group pins (Renovate runs this after a Core bump)",
    )
    source.add_argument(
        "--ha-version",
        help="HA core version whose package_constraints.txt to check against "
        "(fetched from GitHub), e.g. 2026.7.4",
    )
    source.add_argument(
        "--constraints-file",
        type=Path,
        help="Local package_constraints.txt to check against (offline)",
    )
    parser.add_argument(
        "--lock",
        type=Path,
        help="uv.lock whose runtime packages must equal HA's exact pins "
        "(rule 3); pass it only for the Core version the dev group pins",
    )
    return parser


def _run_sync_lock() -> int:
    pyproject = (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    constraints_text = fetch_core_file(dev_group_core_version(pyproject))
    if constraints_text is None:
        return EXIT_CONSTRAINTS_UNREACHABLE
    return sync_lock(_REPO_ROOT / "uv.lock", parse_requirement_lines(constraints_text))


def _read_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as err:
        print(f"ERROR: could not read {path}: {err}", file=sys.stderr)
        return None


def _lock_violations(
    lock: Path, ha_constraints: dict[str, SpecifierSet], origin: str
) -> list[str] | None:
    """Rule 3's violations for ``lock``, or None (reported) if it can't be read."""
    lock_text = _read_text(lock)
    if lock_text is None:
        return None
    try:
        locked = locked_runtime_versions(lock_text)
    except (tomllib.TOMLDecodeError, KeyError) as err:
        print(
            f"ERROR: could not read the runtime closure from {lock}: {err!r}",
            file=sys.stderr,
        )
        return None
    print(f"Checked {len(locked)} locked runtime packages against {origin}.")
    return check_lock_alignment(locked, ha_constraints)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.sync_lock:
        return _run_sync_lock()

    if args.constraints_file is not None:
        constraints_text = _read_text(args.constraints_file)
        if constraints_text is None:
            return 2
        origin = str(args.constraints_file)
    else:
        constraints_text = fetch_core_file(args.ha_version)
        origin = f"HA core {args.ha_version}"
        if constraints_text is None:
            return EXIT_CONSTRAINTS_UNREACHABLE

    ha_constraints = parse_requirement_lines(constraints_text)
    if not ha_constraints:
        print(f"ERROR: no constraints parsed from {origin}", file=sys.stderr)
        return 2

    dependencies = direct_dependencies(
        (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    shared = [
        dep for dep in dependencies if canonicalize_name(dep.name) in ha_constraints
    ]
    print(
        f"Checked {len(dependencies)} direct dependencies against {origin}; "
        f"{len(shared)} overlap HA's constraints:"
    )
    for dep in shared:
        name = canonicalize_name(dep.name)
        print(f"  {name}: ha-mcp '{dep.specifier}' vs HA '{ha_constraints[name]}'")

    violations = check_alignment(
        dependencies,
        ha_constraints,
        vendored_clauses(_REPO_ROOT / "src/ha_mcp/_vendor"),
    )
    if args.lock is not None:
        lock_violations = _lock_violations(args.lock, ha_constraints, origin)
        if lock_violations is None:
            return 2
        violations += lock_violations
    for violation in violations:
        print(f"VIOLATION: {violation}", file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
