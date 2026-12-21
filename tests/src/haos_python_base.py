"""The bake's python-base registry fallback, for the test-time app refresh.

``refresh_dev_addon_source_in_qcow2`` restages the dev app and Supervisor
rebuilds it with ``--pull``, which meets ECR Public's rate limit just as the
bake does; it takes the same Dockerfile rewrite. Loaded by path because
``tests/haos_image_build`` is not importable from the E2E runtime.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "haos_image_build" / "python_base.py"
_spec = importlib.util.spec_from_file_location("haos_image_python_base", _PATH)
assert _spec is not None and _spec.loader is not None
_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_module)

rewrite_python_base = _module.rewrite_python_base


def dev_app_server_version(dockerfile: str, repo_root: Path) -> str:
    """The dev app's Dockerfile with the server reporting the component's
    version, which the server requires of the component; Supervisor's
    BUILD_VERSION stays the per-commit app version the harness stamps."""
    const = repo_root / "custom_components" / "ha_mcp_tools" / "const.py"
    found = re.search(r'^COMPONENT_VERSION = "([^"]+)"$', const.read_text(), re.M)
    build_env = "ENV HA_MCP_BUILD_VERSION=${BUILD_VERSION}"
    if found is None or build_env not in dockerfile:
        raise RuntimeError(f"Cannot set the dev app's server version from {const}")
    return dockerfile.replace(build_env, f"ENV HA_MCP_BUILD_VERSION={found[1]}")
