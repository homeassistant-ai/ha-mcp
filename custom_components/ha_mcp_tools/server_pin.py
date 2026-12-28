"""Which manifest requirement names an ha-mcp server distribution.

The release stamping script uses it for a component from before the bundle,
whose manifest pins its server. Standard library only and no package-relative
imports, so the script loads this file by path without Home Assistant.
"""

from __future__ import annotations

import re

# The distributions a server pin may name; one is installed at a time.
SERVER_DISTS = ("ha-mcp", "ha-mcp-dev")

_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def server_dist(requirement: str) -> str | None:
    """Return the server distribution ``requirement`` names, or None."""
    match = _NAME.match(requirement)
    if match is None:
        return None
    name = re.sub(r"[-_.]+", "-", match.group(1)).lower()
    return name if name in SERVER_DISTS else None
