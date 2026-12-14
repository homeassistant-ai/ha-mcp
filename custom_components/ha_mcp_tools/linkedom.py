"""linkedom, the DOM the card sandboxes run on (issue #2632).

linkedom is an npm package. ``scripts/bundle_component.py`` downloads the
release ``bundle/linkedom.json`` pins, checks it against the pinned integrity
hash and writes it as a plain script to ``bundle/linkedom.js``, which the
release ships like the rest of the bundle; the component only reads that file.
The bundle script loads this module with ``runpy``, so it has no relative
imports.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import tarfile
from pathlib import Path

BUNDLED = Path(__file__).with_name("bundle") / "linkedom.js"


def header(version: str, integrity: str) -> str:
    """The first line of ``bundle/linkedom.js``: the release it was made from."""
    return f"// linkedom {version} {integrity}\n"


def dom_script(tarball: bytes, version: str, integrity: str) -> str:
    """linkedom's single-file build, verified against ``integrity`` and made a
    plain script, under its ``header``."""
    digest = base64.b64encode(hashlib.sha512(tarball).digest()).decode()
    if f"sha512-{digest}" != integrity:
        raise ValueError(
            f"linkedom {version}'s tarball does not match its pinned integrity hash"
        )
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        member = archive.extractfile("package/worker.js")
        if member is None:
            raise ValueError("linkedom tarball has no worker.js")
        source = member.read().decode("utf-8")
    return header(version, integrity) + dom_from_worker(source)


def dom_from_worker(source: str) -> str:
    """linkedom's ``worker.js`` made a plain script that sets ``__linkedom``."""
    source = re.sub(r"^export const ", "const ", source, flags=re.MULTILINE)
    block = re.search(r"^export \{([^}]*)\};?\s*$", source, flags=re.MULTILINE)
    if block is None:
        raise ValueError("linkedom worker.js changed shape")
    names = []
    for item in block.group(1).split(","):
        local, _, exported = item.strip().partition(" as ")
        names.append(f"{exported or local}: {local}")
    exports = "globalThis.__linkedom = {" + ", ".join(names) + "};"
    # A function scope keeps linkedom's internals (its own CSSStyleSheet, ...)
    # from becoming globals a card would mistake for the browser's.
    return "(function () {\n" + source[: block.start()] + exports + "\n})();"
