"""Sync the vendored uvicorn copy the in-process server runs on.

The in-process server shares Home Assistant's Python process, where the shared
``uvicorn`` is loaded by Core's own code (``import mcp`` imports it) before
ha-mcp's install can upgrade it on disk. ``Config.load()`` imports its protocol
classes by name, so a server on the shared copy paired the cached
``uvicorn.config`` with protocol modules read from the newer files, and every
connection was closed without a response (issue #3335). ha-mcp runs that
server on a private copy under ``ha_mcp._vendor.uvicorn`` instead: uvicorn's
own imports are rewritten to it, and so are the ``"uvicorn.<module>:<name>"``
strings ``Config.load()`` imports.

The pin lives in ``src/ha_mcp/_vendor/requirements.txt``; Renovate runs this
script on a bump and ``tests/src/unit/test_vendored_uvicorn.py`` rejects drift.

Usage:
    uv run --no-project --with packaging python scripts/vendor_uvicorn.py
"""

from __future__ import annotations

import io
import re
import shutil
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vendor_fastmcp  # type: ignore[import-not-found]

_VENDOR_DIR = vendor_fastmcp._VENDOR_DIR
_TOP_LEVEL = frozenset({"uvicorn"})
_VENDORED_PREFIX = f"{vendor_fastmcp.VENDOR_PREFIX}.uvicorn."
# A module path Config.load() imports ("uvicorn.protocols.http.h11_impl:H11Protocol")
# or a formatter class its logging config names ("uvicorn.logging.DefaultFormatter").
# Logger names such as "uvicorn.error" match neither and keep their upstream spelling.
_IMPORT_STRING_RE = re.compile(
    r"""(["'])uvicorn\.((?:\w+\.)*\w+:\w+|logging\.\w+Formatter)\1"""
)


def read_pin(pin_file: Path = _VENDOR_DIR / "requirements.txt") -> str:
    for line in pin_file.read_text(encoding="utf-8").splitlines():
        name, separator, version = line.strip().partition("==")
        if separator and vendor_fastmcp.canonical(name) == "uvicorn":
            return version
    raise SystemExit(f"no 'uvicorn==<version>' pin found in {pin_file}")


def _patch(name: str, source: str) -> str:
    source = vendor_fastmcp.rewrite_imports(source, _TOP_LEVEL)
    source = _IMPORT_STRING_RE.sub(
        lambda m: f"{m.group(1)}{_VENDORED_PREFIX}{m.group(2)}{m.group(1)}", source
    )
    if leftover := vendor_fastmcp.remaining_vendored_imports(source, _TOP_LEVEL):
        raise SystemExit(f"{name}: unrewritten imports {leftover}")
    if leftover_string := re.search(r"""["']uvicorn\.[\w.]*(?::|Formatter)""", source):
        raise SystemExit(
            f"{name}: unrewritten import string {leftover_string.group(0)!r}"
        )
    return source


def _stage(wheel_payload: bytes, version: str, staging: Path) -> int:
    extracted = 0
    staging.mkdir(parents=True)
    with zipfile.ZipFile(io.BytesIO(wheel_payload)) as wheel:
        for name in wheel.namelist():
            if not name.startswith("uvicorn/") or name.endswith("/"):
                continue
            relative = name.removeprefix("uvicorn/")
            if "__pycache__" in relative.split("/"):
                continue
            destination = (staging / relative).resolve()
            if not destination.is_relative_to(staging.resolve()):  # CWE-22
                raise SystemExit(
                    f"refusing archive member escaping the vendor dir: {name}"
                )
            data = wheel.read(name)
            if relative.endswith(".py"):
                data = _patch(name, data.decode("utf-8")).encode("utf-8")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            extracted += 1
    if not (staging / "__init__.py").is_file():
        raise SystemExit("wheel layout unexpected: no uvicorn/__init__.py")
    license_text = vendor_fastmcp._license_from_wheel(wheel_payload)
    if license_text is None:
        raise SystemExit(f"no LICENSE found for uvicorn=={version}")
    (staging / "LICENSE").write_bytes(license_text)
    (staging / "VENDORED").write_text(
        f"uvicorn=={version}\n"
        "Vendored by scripts/vendor_uvicorn.py — do not edit by hand.\n",
        encoding="utf-8",
        newline="\n",
    )
    vendor_fastmcp._write_manifest(staging)
    return extracted


def main(vendor_dir: Path = _VENDOR_DIR) -> int:
    version = read_pin(vendor_dir / "requirements.txt")
    target = vendor_dir / "uvicorn"
    staging = target.with_name(target.name + ".incoming")
    shutil.rmtree(staging, ignore_errors=True)
    try:
        extracted = _stage(
            vendor_fastmcp._download_wheel("uvicorn", version), version, staging
        )
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    vendor_fastmcp._promote({target: staging})
    print(f"vendored uvicorn=={version}: {extracted} files -> {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
