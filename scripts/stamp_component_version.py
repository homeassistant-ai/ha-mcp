"""Stamp a Marketplace snapshot with its component and embedded build versions."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from pathlib import Path

# The component's own rule for what a server pin is (standard library only).
_PIN_RULE = Path(__file__).resolve().parents[1] / (
    "custom_components/ha_mcp_tools/server_pin.py"
)
_spec = importlib.util.spec_from_file_location("server_pin", _PIN_RULE)
assert _spec is not None and _spec.loader is not None
server_pin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(server_pin)

SERVER_DISTS = server_pin.SERVER_DISTS
_PLAIN_VERSION = re.compile(r"^\d+\.\d+\.\d+$")
_PIN_VERSION = re.compile(r"^\d+\.\d+\.\d+(\.dev\d+)?$")
_COMPONENT_VERSION = re.compile(r'^COMPONENT_VERSION = "[^"]*"$', re.MULTILINE)
_BUNDLED_VERSION = re.compile(r"^BUNDLED_SERVER_VERSION = .+$", re.MULTILINE)


def _is_server_requirement(requirement: str) -> bool:
    return server_pin.server_dist(requirement) is not None


def stamp(component_dir: Path, version: str, pin: str, dist: str = "ha-mcp") -> None:
    """Rewrite ``manifest.json`` and ``const.py`` under ``component_dir``."""
    if not _PLAIN_VERSION.match(version):
        raise ValueError(f"component version must be X.Y.Z, got {version!r}")
    if not _PIN_VERSION.match(pin):
        raise ValueError(f"pin must be X.Y.Z or X.Y.Z.devN, got {pin!r}")
    if dist not in SERVER_DISTS:
        raise ValueError(f"dist must be one of {SERVER_DISTS}, got {dist!r}")

    manifest_path = component_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    requirements = list(manifest.get("requirements", []))
    pinned = [r for r in requirements if _is_server_requirement(r)]
    const_path = component_dir / "const.py"
    source = const_path.read_text(encoding="utf-8")
    # A component that carries its server names the build it carries.
    bundled = _BUNDLED_VERSION.search(source) is not None
    if bundled and requirements:
        raise ValueError("Bundled components must have an empty requirements list")
    if not bundled and len(pinned) != 1:
        raise ValueError(
            f"expected exactly one ha-mcp requirement in "
            f"{manifest_path}, found {pinned}"
        )
    manifest["requirements"] = [
        f"{dist}=={pin}" if _is_server_requirement(r) else r for r in requirements
    ]
    manifest["version"] = version
    manifest_path.write_text(json.dumps(manifest, indent=4) + "\n", encoding="utf-8")

    stamped, count = _COMPONENT_VERSION.subn(f'COMPONENT_VERSION = "{version}"', source)
    if count != 1:
        raise ValueError(f"expected one COMPONENT_VERSION in {const_path}")
    if bundled:
        stamped, count = _BUNDLED_VERSION.subn(
            (
                "BUNDLED_SERVER_VERSION = COMPONENT_VERSION"
                if pin == version
                else f'BUNDLED_SERVER_VERSION = "{pin}"'
            ),
            stamped,
        )
        if count != 1:
            raise ValueError(f"expected one BUNDLED_SERVER_VERSION in {const_path}")
    const_path.write_text(stamped, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--component-dir", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--pin", required=True)
    parser.add_argument("--dist", default="ha-mcp", choices=SERVER_DISTS)
    args = parser.parse_args(argv)
    try:
        stamp(args.component_dir, args.version, args.pin, args.dist)
    except ValueError as err:
        print(f"stamp_component_version: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
