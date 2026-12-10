"""Regression checks for inspecting Core and selecting component wheels."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import bundle_component as bundle


def test_embedded_inventory_keeps_memory_store_without_cli_and_client_backends():
    pins = set(json.loads(bundle.IMAGE_PINS.read_text())["exact"])
    wheels = bundle.locked_wheels(pins | bundle.SHARED_BOUNDARIES)
    names = {Path(path).name.split("-")[0] for path in wheels}
    assert {"py_key_value_aio", "beartype", "rich", "pygments"} <= names
    assert not names & {
        "email_validator",
        "cyclopts",
        "rich_rst",
        "aiofile",
        "caio",
        "keyring",
    }


def test_inspect_image_reads_docker_even_with_a_matching_host_snapshot(
    tmp_path, monkeypatch
):
    core = "2026.12.1"
    installed = sorted(bundle.SHARED_BOUNDARIES)
    host = tmp_path / "stable.json"
    host.write_text(json.dumps({"core": core, "installed": installed, "exact": []}))
    recorded = tmp_path / "component-image-pins.json"
    recorded.write_text(json.dumps({"core": core, "exact": installed}))
    monkeypatch.setattr(bundle, "IMAGE_PINS", recorded)
    monkeypatch.setattr(
        bundle,
        "Path",
        lambda path: host if path == "/opt/ha-mcp-image/stable.json" else Path(path),
    )

    def docker(args, **kwargs):
        assert f"ghcr.io/home-assistant/home-assistant:{core}" in args
        assert (
            kwargs["input"]
            == Path(bundle.__file__).with_name("component_image.py").read_bytes()
        )
        return subprocess.CompletedProcess(
            args,
            0,
            stdout=json.dumps(
                {"core": core, "installed": installed, "exact": installed}
            ).encode(),
        )

    monkeypatch.setattr(subprocess, "run", docker)
    assert bundle.image_pins(core, check=True, inspect_image=True) == set(installed)


def test_sdist_only_dependency_identifies_package_and_architecture(
    tmp_path, monkeypatch
):
    (tmp_path / "scripts").mkdir()
    shutil.copy(
        bundle.ROOT / "scripts/check_ha_constraint_alignment.py", tmp_path / "scripts"
    )
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "ha-mcp"\nversion = "1"\ndependencies = [{name = "sdist-only"}]\n'
        '[[package]]\nname = "sdist-only"\nversion = "1"\nsdist = {url = "https://example.invalid/pkg.tar.gz"}\n'
    )
    monkeypatch.setattr(bundle, "ROOT", tmp_path)
    with pytest.raises(
        ValueError, match=r"No compatible wheel in uv\.lock for sdist-only on x86_64"
    ):
        bundle.locked_wheels({"ruamel-yaml", "voluptuous-openapi"})
