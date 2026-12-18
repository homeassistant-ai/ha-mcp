"""Keep HA-owned dependencies compatible across component-supported Core versions."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml
from packaging.requirements import Requirement

_ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize(
    ("name", "current", "next_patch", "next_release"),
    [
        ("pydantic", "2.13.4", "2.13.5", "3.0.0"),
        ("httpx", "0.28.1", "0.28.2", "0.29.0"),
    ],
)
def test_ha_owned_requirements_follow_core_updates(
    name, current, next_patch, next_release
):
    """Core chooses these versions, so ha-mcp admits the next ones too."""
    project = tomllib.loads((_ROOT / "pyproject.toml").read_text())
    deps = {
        dep.name: dep for dep in map(Requirement, project["project"]["dependencies"])
    }
    assert current in deps[name].specifier
    assert next_patch in deps[name].specifier
    assert next_release in deps[name].specifier
    if name == "httpx":
        assert deps[name].extras == {"socks"}


@pytest.mark.parametrize(
    ("current_status", "floor_status", "expected"),
    [
        (0, 0, 0),
        (0, 1, 1),
        (1, 0, 1),
        (78, 1, 1),
        (1, 78, 1),
        (0, 2, 1),
        (78, 0, 0),
        (0, 78, 0),
    ],
)
@pytest.mark.parametrize("floor", ["2026.8.0", "2026.8.0b0"])
def test_alignment_checks_both_versions_and_preserves_failures(
    tmp_path, current_status, floor_status, expected, floor
):
    workflow = yaml.safe_load((_ROOT / ".github/workflows/pr.yml").read_text())
    step = next(
        step
        for step in workflow["jobs"]["fast-checks"]["steps"]
        if step.get("name") == "Check dependency alignment with HA core constraints"
    )
    (tmp_path / "hacs.json").write_text(json.dumps({"homeassistant": floor}))
    (tmp_path / "python3").symlink_to(sys.executable)
    uv = tmp_path / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        "version = sys.argv[sys.argv.index('--ha-version') + 1]\n"
        "lock = 'lock' if '--lock' in sys.argv else '-'\n"
        "with Path('checked').open('a') as output:\n"
        "    output.write(f'{version} {lock}\\n')\n"
        f"sys.exit({{'2026.9.1': {current_status}, {floor!r}: {floor_status}}}[version])\n"
    )
    uv.chmod(0o755)
    result = subprocess.run(
        ["bash", "-e", "-c", step["run"]],
        cwd=tmp_path,
        env={
            **os.environ,
            "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}",
            "HA_IMAGE_GHCR": "ghcr.io/home-assistant/home-assistant:2026.9.1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == expected, result.stdout + result.stderr
    # uv.lock follows the image's Core (the dev group pins it), not the floor.
    assert set((tmp_path / "checked").read_text().splitlines()) == {
        f"{floor} -",
        "2026.9.1 lock",
    }
