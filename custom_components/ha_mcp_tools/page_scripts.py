"""The npm builds the card sandboxes run before any card (issues #2632, #3407):
core-js, for the browser APIs QuickJS lacks (``URL``, ``URLSearchParams``,
``structuredClone``), then linkedom, the DOM.

``scripts/bundle_component.py`` downloads the release each
``bundle/<name>.json`` pins, checks it against the pinned integrity hash and
writes it as a plain script to ``bundle/<name>.js``, which the release ships
like the rest of the bundle; the component only reads those files. The bundle
script loads this module with ``runpy``, so it has no relative imports.
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import tarfile
from pathlib import Path
from typing import NamedTuple

BUNDLE = Path(__file__).with_name("bundle")


class Script(NamedTuple):
    """An npm build: ``bundle/<name>.json`` pins it, ``bundle/<name>.js`` is it."""

    name: str
    package: str
    # The file of the package's tarball that is the build.
    member: str


CORE_JS = Script("core-js", "core-js-bundle", "package/minified.js")
LINKEDOM = Script("linkedom", "linkedom", "package/worker.js")
# In the order a sandbox runs them.
SCRIPTS = (CORE_JS, LINKEDOM)


_BUILD = 3


def bundled(script: Script) -> Path:
    return BUNDLE / f"{script.name}.js"


def read_bundled() -> str:
    """The scripts a sandbox runs before any card, in their order."""
    return "\n".join(bundled(s).read_text(encoding="utf-8") for s in SCRIPTS)


def header(script: Script, version: str, integrity: str) -> str:
    """The first line of ``bundle/<name>.js``: the release it was made from, and
    how. Raise ``_BUILD`` when a script is made another way."""
    return f"// {script.package} {version} {integrity} build {_BUILD}\n"


def build(script: Script, tarball: bytes, version: str, integrity: str) -> str:
    """The script's build from ``tarball``, verified against ``integrity``,
    under its ``header``."""
    digest = base64.b64encode(hashlib.sha512(tarball).digest()).decode()
    if f"sha512-{digest}" != integrity:
        raise ValueError(
            f"{script.package} {version}'s tarball does not match its pinned "
            "integrity hash"
        )
    with tarfile.open(fileobj=io.BytesIO(tarball), mode="r:gz") as archive:
        member = archive.extractfile(script.member)
        if member is None:
            raise ValueError(f"{script.package} tarball has no {script.member}")
        source = member.read().decode("utf-8")
    if script is LINKEDOM:
        source = dom_from_worker(source)
    return header(script, version, integrity) + source


# How linkedom tells the elements of a tree that they entered or left the page.
_WALK = re.compile(
    r"    if \(shadowRoots\.has\(element\)\)\n"
    r"      element = shadowRoots\.get\(element\)\.shadowRoot;\n"
    r"    let \{\[NEXT\]: next, \[END\]: end\} = element;\n"
    r"    while \(next !== end\) \{\n"
    r"      if \(next\.nodeType === ELEMENT_NODE\)\n"
    r"        (trigger\w+)\(next\);\n"
    r"      next = next\[NEXT\];\n"
    r"    \}\n"
)


def _walk_every_level(source: str) -> str:
    """linkedom walks only the shadow root of an element that has one; the
    element's own children, and the shadow roots further in, enter and leave the
    page with it, too."""
    source, walks = _WALK.subn(
        r"    const walk = tree => {\n"
        r"      let {[NEXT]: next, [END]: end} = tree;\n"
        r"      while (next !== end) {\n"
        r"        if (next.nodeType === ELEMENT_NODE) {\n"
        r"          \1(next);\n"
        r"          if (shadowRoots.has(next))\n"
        r"            walk(shadowRoots.get(next).shadowRoot);\n"
        r"        }\n"
        r"        next = next[NEXT];\n"
        r"      }\n"
        r"    };\n"
        r"    if (shadowRoots.has(element))\n"
        r"      walk(shadowRoots.get(element).shadowRoot);\n"
        r"    walk(element);\n",
        source,
    )
    if walks != 2:
        raise ValueError("linkedom worker.js changed shape")
    return source


# linkedom writes CSS numbers with Intl.NumberFormat, which QuickJS lacks. Only
# linkedom sees this one: the frontend installs its own where Intl is missing.
_INTL = """var Intl = { NumberFormat: function (locale, options) {
  this.format = function (n) { return String(+n.toFixed(options.maximumFractionDigits)); };
} };
"""


def dom_from_worker(source: str) -> str:
    """linkedom's ``worker.js`` made a plain script that sets ``__linkedom``."""
    source = _walk_every_level(source)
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
    return "(function () {\n" + _INTL + source[: block.start()] + exports + "\n})();"
