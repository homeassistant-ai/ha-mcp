"""Regression tests for the public demo lifecycle."""

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).parents[2] / "lab-setup" / "setup-ha-mcp.sh"


def test_checkout_precedes_release_selection() -> None:
    content = SCRIPT.read_text()
    assert content.index("git clone") < content.index("deploy-demo-release.sh")
    assert "docker image prune" not in content
    assert "CacheDirectory=hamcp-demo" in content


def test_failed_upgrade_restores_previous_release(tmp_path: Path) -> None:
    for tag in ("v1.0.0", "v2.0.0"):
        (tmp_path / tag).mkdir()
    (tmp_path / "previous").symlink_to("v1.0.0")
    (tmp_path / "current").symlink_to("v2.0.0")
    marker = tmp_path / "restart-required"
    marker.touch()
    for result, expected in [("success", "v2.0.0"), ("exit-code", "v1.0.0")]:
        subprocess.run(
            ["bash", SCRIPT.with_name("demo-maintenance.sh"), "recover", tmp_path],
            env={**os.environ, "SERVICE_RESULT": result},
            check=True,
        )
        assert (tmp_path / "current").readlink() == Path(expected)
    assert not marker.exists()
