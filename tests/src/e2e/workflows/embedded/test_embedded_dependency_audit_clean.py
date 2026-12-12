"""Exercise the production dependency audit on the bundle and Core image together."""

from __future__ import annotations

import json

import pytest

_AUDIT_PROBE = """
import json
import sys
sys.path.insert(0, "/config")
from custom_components.ha_mcp_tools import _bundled
from custom_components.ha_mcp_tools.bundled_server import (
    prepare_server, private_distribution, verify_shared_distribution,
)
from custom_components.ha_mcp_tools.dependency_diagnostics import audit_dependency_graph

prepare_server()
root = "ha-mcp"
root_version = private_distribution(root).version
violations = [
    {"package": v.package, "installed": v.installed, "requirement": v.requirement,
     "required_by": v.required_by}
    for v in audit_dependency_graph(
        root, private_path=list(_bundled.__path__), verify_loaded=verify_shared_distribution
    )
]
print(
    "AUDIT_JSON "
    + json.dumps(
        {"root": root, "root_version": root_version, "violations": violations}
    )
)
"""

pytestmark = pytest.mark.embedded_only


def _run_audit_probe(container) -> dict:
    """Run the shipped audit inside the live container; return its report."""
    result = container.get_wrapped_container().exec_run(["python3", "-c", _AUDIT_PROBE])
    output = (result.output or b"").decode("utf-8", "replace")
    assert result.exit_code == 0, (
        f"the in-container dependency audit exited {result.exit_code}. The "
        "audit must be total — it runs inside an error handler, where a "
        f"traceback replaces the failure it was meant to explain:\n{output}"
    )
    marker = "AUDIT_JSON "
    lines = [line for line in output.splitlines() if line.startswith(marker)]
    assert lines, f"the probe printed no report:\n{output}"
    return json.loads(lines[-1][len(marker) :])


def test_dependency_audit_finds_nothing_on_a_healthy_embedded_install(
    ha_container_with_fresh_config,
):
    info = ha_container_with_fresh_config
    report = _run_audit_probe(info["container"])

    assert report["root_version"]
    assert report["violations"] == [], (
        f"Core and bundled {report['root']} {report['root_version']} have incompatible requirements:\n"
        + "\n".join(
            f"  - installed {violation['package']} {violation['installed']} "
            f"does not satisfy {violation['requirement']!r} "
            f"required by {violation['required_by']}"
            for violation in report["violations"]
        )
    )
