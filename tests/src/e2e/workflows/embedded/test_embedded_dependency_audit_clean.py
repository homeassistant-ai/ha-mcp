"""The Home Assistant image satisfies every requirement of the bundled server."""

from __future__ import annotations

import json
import runpy
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[5]
_WALK = Path(__file__).with_name("_requirement_walk.py")
_PROFILE = _REPO_ROOT / "scripts" / "bundle_requirements.py"

_MAIN = """
import json
import sys
sys.path.insert(0, "/config")
from custom_components.ha_mcp_tools import _bundled
from custom_components.ha_mcp_tools.bundled_server import prepare_server

prepare_server()
root = next(
    d for d in distributions(path=_bundled.__path__)
    if canonicalize_name(d.metadata["Name"]) == "ha-mcp"
)
violations = unsatisfied_requirements(
    "ha-mcp",
    list(_bundled.__path__),
    {name: frozenset(extras) for name, extras in PROFILE["extras"].items()},
    frozenset(PROFILE["packages"]),
)
print("AUDIT_JSON " + json.dumps({"root_version": root.version, "violations": violations}))
"""

pytestmark = pytest.mark.embedded_only


def _run_audit_probe(container) -> dict:
    """Walk the installed bundle's requirements inside the live container."""
    profile = runpy.run_path(str(_PROFILE))
    data = json.dumps(
        {
            "extras": {
                name: sorted(extras)
                for name, extras in profile["STANDALONE_ONLY_EXTRAS"].items()
            },
            "packages": sorted(profile["STANDALONE_ONLY_PACKAGES"]),
        }
    )
    probe = (
        _WALK.read_text(encoding="utf-8")
        + f"\nimport json\nPROFILE = json.loads({data!r})\n"
        + _MAIN
    )
    result = container.get_wrapped_container().exec_run(["python3", "-c", probe])
    output = (result.output or b"").decode("utf-8", "replace")
    assert result.exit_code == 0, (
        f"the in-container requirement walk exited {result.exit_code}:\n{output}"
    )
    marker = "AUDIT_JSON "
    lines = [line for line in output.splitlines() if line.startswith(marker)]
    assert lines, f"the probe printed no report:\n{output}"
    return json.loads(lines[-1][len(marker) :])


def test_the_image_satisfies_every_requirement_of_the_bundled_server(
    ha_container_with_fresh_config,
):
    report = _run_audit_probe(ha_container_with_fresh_config["container"])

    assert report["root_version"]
    assert report["violations"] == [], (
        f"The image and bundled ha-mcp {report['root_version']} have incompatible requirements:\n"
        + "\n".join(
            f"  - installed {violation['package']} {violation['installed']} "
            f"does not satisfy {violation['requirement']!r} "
            f"required by {violation['required_by']}"
            for violation in report["violations"]
        )
    )
