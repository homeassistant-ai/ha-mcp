"""Pin and fetch the dependency wheels for the official Home Assistant images."""

from __future__ import annotations

import argparse
import hashlib
import json
import runpy
import subprocess
import tomllib
import urllib.request
from collections.abc import Iterable
from pathlib import Path
from urllib.parse import urlsplit

import yaml  # type: ignore[import-untyped]
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import canonicalize_name, parse_wheel_filename

ROOT = Path(__file__).resolve().parents[1]
BUNDLE = ROOT / "custom_components/ha_mcp_tools/bundle"
IMAGE_PINS = ROOT / "scripts/component-image-pins.json"
EMBEDDED_PROFILE = runpy.run_path(str(BUNDLE.parent / "bundle_requirements.py"))
# Shared with Core for schema types, its TLS trust store, and native Pydantic errors.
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
    # Image caps constrain versions even for standalone-only dependencies. They
    # do not make an otherwise unreachable package part of the embedded server.
    caps = runpy.run_path(str(Path(__file__).with_name("sync_ha_image_caps.py")))
    cap_only = {
        name for name, markers in caps["root_markers"](lock).items() if not markers
    }
    # Only disregard caps from the omitted CLI and storage backend trees.
    # A dependency reached through any retained package still wins.
    unused = set(EMBEDDED_PROFILE["STANDALONE_ONLY_PACKAGES"])
    store = rows.get("py-key-value-aio", {}).get("optional-dependencies", {})
    for extra in EMBEDDED_PROFILE["STANDALONE_ONLY_EXTRAS"]["py-key-value-aio"]:
        unused.update(edge["name"] for edge in store.get(extra, []))
    for name in tuple(unused & rows.keys()):
        unused.update(contracts["locked_runtime_versions"](lock, root=name))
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
                exclude_root_packages=EMBEDDED_PROFILE["STANDALONE_ONLY_PACKAGES"]
                | (cap_only & unused),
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


def fetch_wheels(wheels: dict[str, tuple[str, str]]) -> None:
    """Leave exactly the locked wheels in the component, each matching its hash.

    Git ignores them: a release build or a test run downloads them here.
    """
    for relative, (url, digest) in wheels.items():
        path = BUNDLE / relative
        if path.is_file():
            with path.open("rb") as existing:
                if hashlib.file_digest(existing, "sha256").hexdigest() == digest:
                    continue
        with urllib.request.urlopen(url, timeout=60) as response:
            payload = response.read()
        if hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError(f"Wheel hash mismatch: {relative}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    for old in BUNDLE.glob("*/*.whl"):
        if old.relative_to(BUNDLE).as_posix() not in wheels:
            old.unlink()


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
        help="Download the inventory's wheels into the component",
    )
    parser.add_argument(
        "--inspect-image",
        action="store_true",
        help="Compare the recorded pins with the official image",
    )
    args = parser.parse_args()
    refresh_dependencies(
        check=args.check, inspect_image=args.inspect_image, fetch=args.wheels
    )


if __name__ == "__main__":
    main()
