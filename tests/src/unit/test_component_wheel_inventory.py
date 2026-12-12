"""Regression checks for inspecting Core and selecting component wheels."""

import contextlib
import hashlib
import io
import json
import shutil
import subprocess
import urllib.request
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


def test_a_checkout_without_wheels_passes_the_inventory_check(tmp_path, monkeypatch):
    checkout = tmp_path / "bundle"
    checkout.mkdir()
    shutil.copy(bundle.BUNDLE / "wheels.json", checkout)
    monkeypatch.setattr(bundle, "BUNDLE", checkout)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda *args, **kwargs: pytest.fail("The check downloaded a wheel"),
    )
    bundle.refresh_dependencies(check=True, inspect_image=False, fetch=False)
    assert [path.name for path in checkout.iterdir()] == ["wheels.json"]


def _serve(monkeypatch, files):
    requested = []

    def urlopen(url, timeout):
        requested.append(url)
        return contextlib.closing(io.BytesIO(files[url]))

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return requested


def test_fetch_leaves_exactly_the_locked_wheels_in_the_component(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    kept, fresh = b"already here", b"downloaded"
    (tmp_path / "common").mkdir()
    (tmp_path / "common/kept-1-py3-none-any.whl").write_bytes(kept)
    (tmp_path / "common/stale-1-py3-none-any.whl").write_bytes(b"old build")
    (tmp_path / "common/dropped-1-py3-none-any.whl").write_bytes(b"no longer pinned")
    urls = {
        name: f"https://files.invalid/{name}" for name in ("kept", "stale", "native")
    }
    requested = _serve(monkeypatch, {urls["stale"]: fresh, urls["native"]: fresh})
    bundle.fetch_wheels(
        {
            "common/kept-1-py3-none-any.whl": (
                urls["kept"],
                hashlib.sha256(kept).hexdigest(),
            ),
            "common/stale-1-py3-none-any.whl": (
                urls["stale"],
                hashlib.sha256(fresh).hexdigest(),
            ),
            "cp314-musl-x86_64/native-1-cp314-cp314-musllinux_1_2_x86_64.whl": (
                urls["native"],
                hashlib.sha256(fresh).hexdigest(),
            ),
        }
    )
    assert sorted(requested) == sorted([urls["stale"], urls["native"]])
    assert {
        path.relative_to(tmp_path).as_posix(): path.read_bytes()
        for path in tmp_path.glob("*/*.whl")
    } == {
        "common/kept-1-py3-none-any.whl": kept,
        "common/stale-1-py3-none-any.whl": fresh,
        "cp314-musl-x86_64/native-1-cp314-cp314-musllinux_1_2_x86_64.whl": fresh,
    }


def test_fetch_refuses_a_wheel_that_does_not_match_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "BUNDLE", tmp_path)
    url = "https://files.invalid/tampered"
    _serve(monkeypatch, {url: b"tampered"})
    relative = "common/tampered-1-py3-none-any.whl"
    with pytest.raises(ValueError, match="Wheel hash mismatch: " + relative):
        bundle.fetch_wheels({relative: (url, hashlib.sha256(b"published").hexdigest())})
    assert not list(tmp_path.glob("*/*.whl"))
