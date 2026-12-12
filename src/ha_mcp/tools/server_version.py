"""The running ha-mcp version against the one installed on disk.

``__version__`` is frozen when the process first imports ha_mcp, so after an
in-place update the running process keeps reporting the old version while the
disk already carries the new one. Reporting both turns a "which server am I
talking to" hunt into a single tool call.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

from ha_mcp import __version__

from .._version import get_version, is_dev_version, is_embedded

logger = logging.getLogger(__name__)


def detect_installed_version() -> str | None:
    """Read the installed wheel in Core or the standalone package version."""
    if is_embedded():
        from custom_components.ha_mcp_tools.diagnostics import installed_server_version

        return installed_server_version()

    try:
        importlib.invalidate_caches()
    except KeyError as e:
        # Python 3.14 raises here when a package is installed as a setuptools
        # editable, as homeassistant is in the official container image
        # (#1891); a read without the refresh still beats none.
        logger.warning("importlib.invalidate_caches() failed: %s", e)
    try:
        version = get_version()
    except Exception as e:  # noqa: BLE001
        logger.info("Installed-version probe failed: %s", e)
        return None
    return None if version == "unknown" else version


def version_mismatch(installed: str | None) -> bool:
    """True when ``installed`` is not the version this process imported.

    A failed probe (None) is no mismatch.
    """
    return bool(installed and installed != __version__)


def running_version_report() -> tuple[dict[str, Any], list[str]]:
    """``info``'s version fields, and a warning when they disagree or the
    installed version cannot be read.

    ``server_version`` is the running one. In-process the hint names a Home
    Assistant restart, as the component's own staleness warning does.
    """
    installed = detect_installed_version()
    mismatch = version_mismatch(installed)
    fields = {
        "server_version": __version__,
        "installed_version": installed,
        "version_mismatch": mismatch,
        "is_dev_build": is_dev_version(__version__),
    }
    warnings: list[str] = []
    if is_embedded():
        from custom_components.ha_mcp_tools import bundled_server
        from custom_components.ha_mcp_tools.diagnostics import installed_server_source

        # Each equals ``git rev-parse <commit>:src/ha_mcp`` for the commit it was
        # built from. Two builds of one version differ only here.
        running = fields["running_server_source"] = (
            bundled_server.running_server_source()
        )
        on_disk = fields["installed_server_source"] = installed_server_source()
        if running and on_disk and running != on_disk:
            warnings.append(
                "The installed server archive was built from other source than "
                "the running server; restart Home Assistant to run it."
            )
    if installed is None:
        warnings.append(
            "Could not read the installed server version; the running and "
            "installed versions were not compared."
        )
    elif mismatch:
        restart = "Home Assistant" if is_embedded() else "the server"
        warnings.append(
            f"Running {__version__}, but {installed} is installed; restart "
            f"{restart} to finish applying the update."
        )
    return fields, warnings
