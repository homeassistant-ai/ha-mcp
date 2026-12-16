"""Refresh the component's private server wheel, locked Linux runtime and page
scripts (core-js and linkedom).

Run from a checkout with the skills submodule initialized. The source wheel
uses the same build backend and package data as the standalone distribution.
Third-party wheel filenames and digests come exclusively from uv.lock, and each
page script's release and integrity from ``bundle/<name>.json``. Git holds none
of the wheels, archives or page scripts: a release ships them in its ZIP.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zipfile import ZIP_DEFLATED, ZipFile

import yaml  # type: ignore[import-untyped]
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "custom_components/ha_mcp_tools/bundle"
IMAGE_PINS = ROOT / "scripts/component-image-pins.json"
EMBEDDED_PROFILE = runpy.run_path(
    str(Path(__file__).with_name("bundle_requirements.py"))
)
PAGE_SCRIPTS = runpy.run_path(
    str(ROOT / "custom_components/ha_mcp_tools/page_scripts.py")
)
NPM_REGISTRY = "https://registry.npmjs.org"
# Kept by the boundary probes in tests/src/unit/test_component_shared_boundaries.py.
SHARED_BOUNDARIES = {"typing-extensions", "certifi", "pydantic-core"}


def image_pins(version: str, *, check: bool, inspect_image: bool) -> set[str]:
    """Reuse the recorded image facts for lock changes; recapture on a Core bump."""
    recorded = json.loads(IMAGE_PINS.read_text()) if IMAGE_PINS.exists() else {}
    if recorded.get("core") == version and not inspect_image:
        return set(recorded["exact"])
    # Renovate receives a read-only snapshot from its host runner, which owns
    # the Docker daemon. Ordinary generators query the versioned image directly.
    host_snapshot = Path("/opt/ha-mcp-image/stable.json")
    contract = (
        json.loads(host_snapshot.read_text())
        if not inspect_image and host_snapshot.exists()
        else {}
    )
    if contract.get("core") != version:
        result = subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-i",
                "--network=none",
                "--entrypoint",
                "python",
                f"ghcr.io/home-assistant/home-assistant:{version}",
                "-",
            ],
            input=Path(__file__).with_name("component_image.py").read_bytes(),
            check=True,
            stdout=subprocess.PIPE,
        )
        contract = json.loads(result.stdout)
    if (
        contract["core"] != version
        or not set(contract["installed"]) >= SHARED_BOUNDARIES
    ):
        raise ValueError(f"Unexpected runtime in the Home Assistant {version} image")
    snapshot = {"core": version, "exact": sorted(contract["exact"])}
    if check and recorded != snapshot:
        raise SystemExit("Stale Core image pins; regenerate the component bundle")
    if not check:
        IMAGE_PINS.write_text(json.dumps(snapshot, indent=2) + "\n", newline="\n")
    return set(snapshot["exact"])


def locked_wheels(shared: set[str]) -> dict[str, tuple[str, str]]:
    """Relative path, download URL and SHA-256 for each supported wheel."""
    lock = (ROOT / "uv.lock").read_text()
    rows = {row["name"]: row for row in tomllib.loads(lock)["package"]}
    contracts = runpy.run_path(str(ROOT / "scripts/check_ha_constraint_alignment.py"))
    result = {}
    for arch in ("x86_64", "aarch64"):
        platforms = [f"musllinux_1_{minor}_{arch}" for minor in (2, 1)]
        tags = list(cpython_tags((3, 14), abis=["cp314"], platforms=platforms))
        tags.extend(compatible_tags((3, 14), interpreter="cp314", platforms=platforms))
        order = {tag: i for i, tag in enumerate(tags)}
        environment = {
            "sys_platform": "linux",
            "os_name": "posix",
            "platform_system": "Linux",
            "platform_machine": arch,
            "platform_python_implementation": "CPython",
            "implementation_name": "cpython",
            "python_version": "3.14",
            "python_full_version": "3.14.0",
        }
        runtime = set(
            contracts["locked_runtime_versions"](
                lock,
                environment=environment,
                exclude_root_extras=EMBEDDED_PROFILE["STANDALONE_ONLY_EXTRAS"],
                exclude_root_packages=EMBEDDED_PROFILE["STANDALONE_ONLY_PACKAGES"],
            )
        )
        # Component-only dependencies are absent from the server's package metadata.
        runtime.update(("ruamel-yaml", "voluptuous-openapi"))
        for name in sorted(runtime - shared):
            candidates = []
            for wheel in rows[name].get("wheels", []):
                filename = Path(urlsplit(wheel["url"]).path).name
                wheel_tags = parse_wheel_filename(filename)[3]
                if compatible := order.keys() & wheel_tags:
                    candidates.append(
                        (min(order[tag] for tag in compatible), filename, wheel)
                    )
            if not candidates:
                raise ValueError(f"No compatible wheel in uv.lock for {name} on {arch}")
            _, filename, wheel = min(candidates, key=lambda item: item[:2])
            directory = (
                "common" if filename.endswith("-none-any.whl") else f"cp314-musl-{arch}"
            )
            result[f"{directory}/{filename}"] = (
                wheel["url"],
                wheel["hash"].split(":", 1)[1],
            )
    return result


def sync_wheel_ignores(wheels: Iterable[str], *, check: bool) -> None:
    """Let other root uv ignores take precedence over generated wheel entries."""
    names = {canonicalize_name(Path(path).name.split("-")[0]) for path in wheels}
    dependabot = ROOT / ".github/dependabot.yml"
    original = dependabot.read_text(encoding="utf-8")
    sync = runpy.run_path(str(ROOT / "scripts/sync_dev_integration_pins.py"))
    markers = ("# component-wheels:start", "# component-wheels:end")
    outside = sync["replace_block"](original, [], markers)
    root_uv = next(
        entry
        for entry in yaml.safe_load(outside)["updates"]
        if entry["package-ecosystem"] == "uv" and entry.get("directory") == "/"
    )
    for rule in root_uv.get("ignore", []):
        name = canonicalize_name(rule["dependency-name"])
        if name in names and rule.keys() != {"dependency-name"}:
            raise ValueError(
                f"Bundled dependency {name} has a partial Dependabot ignore"
            )
        names.discard(name)
    updated = sync["replace_block"](
        outside, [f'- dependency-name: "{name}"' for name in sorted(names)], markers
    )
    if check and original != updated:
        raise SystemExit("Stale Dependabot component wheel ignores")
    if not check:
        dependabot.write_text(updated, encoding="utf-8", newline="\n")


def refresh_dependencies(*, check: bool, inspect_image: bool, fetch: bool) -> None:
    """Regenerate or check the committed inventory; fetch its wheels when asked."""
    contracts = runpy.run_path(str(ROOT / "scripts/check_ha_constraint_alignment.py"))
    version = contracts["dev_group_core_version"]((ROOT / "pyproject.toml").read_text())
    shared = (
        image_pins(version, check=check, inspect_image=inspect_image)
        | SHARED_BOUNDARIES
    )
    wheels = locked_wheels(shared)
    sync_wheel_ignores(wheels, check=check)
    index = json.dumps(sorted(wheels), indent=2) + "\n"
    inventory = BUNDLE / "wheels.json"
    if check:
        if inventory.read_text(encoding="utf-8") != index:
            raise SystemExit("Stale component wheel inventory")
    else:
        inventory.write_text(index, encoding="utf-8", newline="\n")
    if fetch:
        fetch_wheels(wheels)


_NETWORK_FAILURES = (
    urllib.error.URLError,
    TimeoutError,
    ConnectionError,
    http.client.HTTPException,
)


def _download(url: str, *, attempts: int, pause: float) -> bytes:
    """``url``'s body. A network failure is tried again, up to ``attempts``
    times in all; the last one is raised as it is."""
    attempt = 1
    while True:
        try:
            with urllib.request.urlopen(url, timeout=60) as response:
                payload: bytes = response.read()
                return payload
        except _NETWORK_FAILURES as exc:
            print(
                f"Download {attempt}/{attempts} of {url} failed: {exc}", file=sys.stderr
            )
            if attempt >= attempts:
                raise
        attempt += 1
        time.sleep(pause)


def fetch_wheels(
    wheels: dict[str, tuple[str, str]], *, attempts: int = 3, pause: float = 5.0
) -> None:
    """Leave exactly the locked wheels in the component, each matching its hash.

    Git ignores them: a release build or a test run downloads them here. A
    wheel whose download fails on the network is tried again (``attempts`` in
    all, ``pause`` seconds apart); one that does not match its hash is not.
    """
    for relative, (url, digest) in wheels.items():
        path = BUNDLE / relative
        if path.is_file():
            with path.open("rb") as existing:
                if hashlib.file_digest(existing, "sha256").hexdigest() == digest:
                    continue
        payload = _download(url, attempts=attempts, pause=pause)
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"Wheel hash mismatch: {relative}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    for old in BUNDLE.glob("*/*.whl"):
        if old.relative_to(BUNDLE).as_posix() not in wheels:
            old.unlink()


def refresh_page_script(
    script: Any, *, check: bool, fetch: bool, attempts: int = 3, pause: float = 5.0
) -> None:
    """Keep ``bundle/<name>.json``'s integrity the registry's for its pinned
    version, and with ``fetch`` that release in ``bundle/<name>.js``.

    A refresh reads the integrity from the npm registry, so a version bump
    needs only this script. ``check`` writes no pin: one whose integrity is
    not its version's fails when ``fetch`` downloads the release.
    ``<name>.js`` starts with the release it was made from and is
    downloaded again only when the pin names another.
    """
    pin_file = BUNDLE / f"{script.name}.json"
    pin = json.loads(pin_file.read_text(encoding="utf-8"))
    version = pin.get("version")
    if not isinstance(version, str) or not isinstance(pin.get("integrity"), str):
        raise SystemExit(f"bundle/{pin_file.name} needs a version and an integrity")
    package = f"{NPM_REGISTRY}/{script.package}"
    if not check:
        metadata = json.loads(
            _download(f"{package}/{version}", attempts=attempts, pause=pause)
        )
        pin = {"version": version, "integrity": metadata["dist"]["integrity"]}
        pin_file.write_text(
            json.dumps(pin, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
    if not fetch:
        return
    target = BUNDLE / f"{script.name}.js"
    expected = PAGE_SCRIPTS["header"](script, version, pin["integrity"])
    if target.is_file():
        with target.open(encoding="utf-8") as existing:
            if existing.readline() == expected:
                return
    tarball = _download(
        f"{package}/-/{script.package}-{version}.tgz", attempts=attempts, pause=pause
    )
    try:
        built = PAGE_SCRIPTS["build"](script, tarball, version, pin["integrity"])
    except ValueError as exc:
        if check:
            raise SystemExit(
                f"Stale bundle/{pin_file.name} ({exc}); regenerate the component bundle"
            ) from exc
        raise
    # Only a whole file takes the final name: the check above reads its header.
    partial = target.with_name(target.name + ".tmp")
    partial.write_text(built, encoding="utf-8", newline="\n")
    partial.replace(target)


def server_source() -> str:
    """Git's tree id of ``src/ha_mcp`` as checked out, uncommitted changes included.

    ``git rev-parse <commit>:src/ha_mcp`` gives the same id for a commit.
    """
    with tempfile.TemporaryDirectory() as scratch:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(scratch) / "index")}
        for command in (["read-tree", "HEAD"], ["add", "-A", "--", "src/ha_mcp"]):
            subprocess.run(["git", *command], cwd=ROOT, env=env, check=True)
        tree = subprocess.run(
            ["git", "write-tree", "--prefix=src/ha_mcp/"],
            cwd=ROOT,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        )
    return tree.stdout.strip()


def build_archives(*, verify: bool) -> None:
    """Package this checkout, including the selected skills submodule."""
    subprocess.run(
        [
            "git",
            "submodule",
            "update",
            "--init",
            "--",
            "src/ha_mcp/resources/skills-vendor",
        ],
        cwd=ROOT,
        check=True,
    )
    if not (ROOT / "src/ha_mcp/resources/skills-vendor/skills").is_dir():
        raise SystemExit("The checkout has no skills submodule to include")
    with tempfile.TemporaryDirectory() as staging:
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", staging],
            cwd=ROOT,
            env={**os.environ, "SOURCE_DATE_EPOCH": "315532800"},
            check=True,
        )
        (wheel,) = Path(staging).glob("*.whl")
        build = runpy.run_path(str(ROOT / "scripts/bundle_imports.py"))
        changes = Path(staging) / "private-imports.zip"
        build["write_relocations"]([wheel, *sorted(BUNDLE.glob("*/*.whl"))], changes)
        with ZipFile(changes, "a") as overlay:
            index = (BUNDLE / "wheels.json").read_text(encoding="utf-8")
            # The inventory these archives belong to, then the source they are.
            digest = hashlib.sha256(index.encode()).hexdigest()
            overlay.comment = f"{digest} {server_source()}".encode()
        for source, name in ((wheel, "server.whl"), (changes, "private-imports.zip")):
            target = BUNDLE / name
            if verify:
                if not target.exists() or source.read_bytes() != target.read_bytes():
                    raise SystemExit(f"{name} does not match this checkout")
            else:
                shutil.copyfile(source, target)


def write_release_zip(target: Path) -> None:
    """Write the release asset: the tracked component and its built bundle.

    The Marketplace extracts it as the integration's directory.
    """
    component = BUNDLE.parent
    inventory = json.loads((BUNDLE / "wheels.json").read_text(encoding="utf-8"))
    expected = {
        "wheels.json",
        "server.whl",
        "private-imports.zip",
        *(
            f"{script.name}.{kind}"
            for script in PAGE_SCRIPTS["SCRIPTS"]
            for kind in ("json", "js")
        ),
        *inventory,
    }
    found = {
        path.relative_to(BUNDLE).as_posix()
        for path in BUNDLE.rglob("*")
        if path.is_file()
    }
    if found != expected:
        raise SystemExit(
            f"The bundle differs from its inventory: {sorted(found ^ expected)}"
        )
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", component.relative_to(ROOT).as_posix()],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.split("\0")
    files = {ROOT / name for name in tracked if name} | {
        BUNDLE / name for name in expected
    }
    with ZipFile(target, "w", ZIP_DEFLATED) as archive:
        for path in sorted(files):
            archive.write(path, path.relative_to(component).as_posix())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--check",
        action="store_true",
        help="Fail on a stale inventory instead of rewriting it",
    )
    parser.add_argument(
        "--wheels",
        action="store_true",
        help="Download the inventory's wheels and page scripts into the component",
    )
    parser.add_argument(
        "--inspect-image",
        action="store_true",
        help="Compare the recorded pins with the official image",
    )
    parser.add_argument(
        "--archives",
        choices=("build", "verify"),
        help="Build or verify the two source-derived archives",
    )
    parser.add_argument(
        "--zip",
        type=Path,
        metavar="PATH",
        help="Write the release ZIP of the component with its built bundle",
    )
    args = parser.parse_args()
    # Building the archives reads the wheels, so it fetches them too.
    fetch = args.wheels or bool(args.archives)
    refresh_dependencies(
        check=args.check, inspect_image=args.inspect_image, fetch=fetch
    )
    for script in PAGE_SCRIPTS["SCRIPTS"]:
        refresh_page_script(script, check=args.check, fetch=fetch)
    if args.archives:
        build_archives(verify=args.archives == "verify")
    if args.zip:
        write_release_zip(args.zip)


if __name__ == "__main__":
    main()
