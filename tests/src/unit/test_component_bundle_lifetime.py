"""The embedded component unpacks once per process and releases its temporary files."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest

from custom_components.ha_mcp_tools import bundled_server, const
from custom_components.ha_mcp_tools.native_bundle import native_directory

from ._embedded_server_core import cold_bundle


def test_marketplace_download_before_restart_cannot_publish_a_different_build(
    tmp_path,
    monkeypatch,
):
    monkeypatch.setattr(const, "BUNDLED_SERVER_VERSION", "0.0.1.dev123")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    loader = cold_bundle(bundled_server.BUNDLE, monkeypatch)
    with pytest.raises(
        loader.LoadedVersionMismatch, match=r"0\.0\.1\.dev123.*Restart Home Assistant"
    ):
        loader.prepare_server()
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(sys.platform != "linux", reason="Official Core images run Linux")
def test_native_parent_lock_reports_a_busy_cache(tmp_path):
    import fcntl

    peer = os.open(tmp_path, os.O_DIRECTORY)
    fcntl.flock(peer, fcntl.LOCK_EX)
    # Release even a blocking implementation so a regression cannot hang pytest.
    release = threading.Timer(14, fcntl.flock, args=(peer, fcntl.LOCK_UN))
    release.start()
    try:
        with (
            pytest.raises(ImportError, match="native cache is busy"),
            native_directory(tmp_path),
        ):
            pytest.fail("A busy cache must stop startup before the peer releases it")
    finally:
        release.cancel()
        release.join()
        os.close(peer)


@pytest.mark.skipif(sys.platform != "linux", reason="Official Core images run Linux")
def test_unremovable_stale_directory_allows_fresh_extraction(
    tmp_path, caplog, monkeypatch
):
    stale = tmp_path / "native-stale"
    stale.mkdir()
    remove = shutil.rmtree

    def remove_except_stale(path, **kwargs):
        if path == stale:
            raise PermissionError("stale directory")
        return remove(path, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", remove_except_stale)
    with native_directory(tmp_path) as fresh:
        assert Path(fresh).is_dir() and Path(fresh) != stale
    assert not Path(fresh).exists()
    assert str(stale) in caplog.text


@pytest.mark.skipif(sys.platform != "linux", reason="Official Core images run Linux")
def test_unreadable_stale_native_directory_is_preserved(tmp_path, monkeypatch, caplog):
    stale = tmp_path / "native-stale"
    stale.mkdir()
    open_directory = os.open

    def open_except_stale(path, *args, **kwargs):
        if path == stale:
            raise PermissionError("previous Core user owns this directory")
        return open_directory(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_except_stale)
    with native_directory(tmp_path) as fresh:
        assert Path(fresh).is_dir() and Path(fresh) != stale
    assert stale.is_dir() and str(stale) in caplog.text


def test_native_inventory_cannot_omit_an_installed_wheel(tmp_path, monkeypatch):
    bundle = tmp_path / "config/custom_components/ha_mcp_tools/bundle"
    bundle.mkdir(parents=True)
    for path in bundled_server.BUNDLE.iterdir():
        if path.name != "wheels.json":
            (bundle / path.name).symlink_to(path, target_is_directory=path.is_dir())
    inventory = json.loads((bundled_server.BUNDLE / "wheels.json").read_text())
    missing = next(
        name for name in inventory if name.startswith("cp314-musl-x86_64/watchfiles-")
    )
    inventory.remove(missing)
    (bundle / "wheels.json").write_text(json.dumps(inventory))
    loader = cold_bundle(bundle, monkeypatch)
    monkeypatch.setattr(loader.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(
        loader.sysconfig, "get_config_var", lambda key: "cpython-314-x86_64-linux-musl"
    )

    with pytest.raises(ImportError, match=r"wheels\.json.*watchfiles"):
        loader.prepare_server()


@pytest.mark.parametrize("damage", ["null", "missing_wheel_and_row"])
def test_damaged_inventory_is_a_bundle_error(tmp_path, monkeypatch, damage):
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    index = json.loads((bundled_server.BUNDLE / "wheels.json").read_text())
    missing = next(
        name for name in index if name.startswith("cp314-musl-x86_64/watchfiles-")
    )
    for path in bundled_server.BUNDLE.iterdir():
        if path.name == "wheels.json":
            continue
        if path.name == "cp314-musl-x86_64":
            (bundle / path.name).mkdir()
            for wheel in path.glob("*.whl"):
                if wheel.name != Path(missing).name:
                    (bundle / path.name / wheel.name).symlink_to(wheel)
        else:
            (bundle / path.name).symlink_to(path, target_is_directory=path.is_dir())
    index.remove(missing)
    if damage == "null":
        index.append(None)
    (bundle / "wheels.json").write_text(json.dumps(index))
    loader = cold_bundle(bundle, monkeypatch)
    with pytest.raises(ImportError, match=r"wheels\.json"):
        loader.prepare_server()


def test_private_logging_uses_core_without_importing_the_public_server():
    probe = """
import logging
import os
import sys
from custom_components.ha_mcp_tools.bundled_server import server_module

os.environ["FASTMCP_LOG_ENABLED"] = "true"
os.environ["HA_MCP_EMBEDDED"] = "1"
fastmcp = server_module("_vendor.fastmcp")
assert "ha_mcp" not in sys.modules
assert not fastmcp.settings.log_enabled
assert os.environ["FASTMCP_LOG_ENABLED"] == "true"
# Its records reach Core's handlers: none of its own, and nothing stops them.
logger = server_module("_vendor.fastmcp.server.server").logger
while logger is not logging.root:
    assert not logger.handlers and logger.propagate, logger.name
    logger = logger.parent
"""
    subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
        timeout=90,
    )


def test_each_process_extracts_and_cleans_up_its_bundle(tmp_path):
    probe = """
from pathlib import Path
from custom_components.ha_mcp_tools import _bundled
from custom_components.ha_mcp_tools.bundled_server import prepare_component

prepare_component()
root = Path(_bundled.__path__[-1])
assert (root / "voluptuous_openapi" / "__init__.py").is_file()
prepare_component()
assert _bundled.__path__.count(str(root)) == 1
assert Path(_bundled.__path__[-1]) == root
print(root)
"""
    roots = []
    for _ in range(2):
        path = Path(
            subprocess.check_output(
                [sys.executable, "-c", probe],
                cwd=Path(__file__).resolve().parents[3],
                env={**os.environ, "TMPDIR": str(tmp_path)},
                text=True,
            ).strip()
        )
        assert path.parent == tmp_path
        assert not path.exists()
        roots.append(path)
    assert roots[0] != roots[1]


def test_atexit_cleanup_avoids_main_thread_blocking_call_warning(tmp_path):
    probe = """
import asyncio
import sys
from pathlib import Path
from custom_components.ha_mcp_tools.bundled_server import prepare_component
from homeassistant import block_async_io

prepare_component()
roots = list(Path(sys.argv[1]).glob("ha_mcp_tools_component-*"))
assert len(roots) == 1, roots
block_async_io.enable()
asyncio.run(asyncio.sleep(0))
print(roots[0])
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path)],
        cwd=Path(__file__).resolve().parents[3],
        env={**os.environ, "TMPDIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=True,
        timeout=90,
    )
    path = Path(result.stdout.strip())
    assert path.parent == tmp_path
    assert not path.exists()
    assert "Detected blocking call" not in result.stderr


@pytest.mark.skipif(sys.platform != "linux", reason="Official Core images run Linux")
def test_native_wheels_survive_peer_start_and_are_reaped_after_a_crash(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    bundle = Path("custom_components/ha_mcp_tools/bundle")
    installed = tmp_path / "config" / bundle
    installed.parent.mkdir(parents=True)
    installed.symlink_to(repo / bundle, target_is_directory=True)
    temporary = tmp_path / "tmp"
    temporary.mkdir()
    probe = """
import os, sys
from pathlib import Path
from unittest.mock import patch
from custom_components.ha_mcp_tools import bundled_server as loader
loader.BUNDLE = Path(sys.argv[1])
with patch.object(loader.sysconfig, "get_config_var", return_value="cpython-314-x86_64-linux-musl"), \\
     patch.object(loader.platform, "machine", return_value="x86_64"):
    loader.prepare_server()
from importlib.util import find_spec
def unpacked(name):
    spec = find_spec(f"custom_components.ha_mcp_tools._bundled.{name}")
    return Path(spec.submodule_search_locations[0]).parent
native, pure = unpacked("pydantic_monty"), unpacked("ha_mcp")
print(native, pure, sep="\\n", flush=True)
if input() == "crash":
    os._exit(0)
"""

    def start():
        return subprocess.Popen(
            [sys.executable, "-c", probe, str(installed)],
            cwd=repo,
            env={**os.environ, "TMPDIR": str(temporary)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def paths(proc):
        native = Path(proc.stdout.readline().strip())
        pure = Path(proc.stdout.readline().strip())
        assert native.parent == tmp_path / "config/.cache/ha_mcp_tools"
        assert native.stat().st_mode & 0o777 == 0o700
        assert pure.parent == temporary
        assert (native / "pydantic_monty").is_dir()
        assert (pure / "ha_mcp").is_dir()
        return native

    with start() as first:
        try:
            original = paths(first)
            with start() as second:
                try:
                    peer = paths(second)
                    assert peer != original and original.is_dir()
                finally:
                    second.communicate("exit\n", timeout=30)
            assert not peer.exists()
        finally:
            first.communicate("crash\n", timeout=30)
    assert original.is_dir()
    with start() as third:
        try:
            fresh = paths(third)
            assert fresh != original and not original.exists()
        finally:
            third.communicate("exit\n", timeout=30)
    assert not fresh.exists()


def test_bundled_plugins_resolve_privately_beside_other_packages_plugins():
    probe = """
from importlib.metadata import distributions, entry_points
from custom_components.ha_mcp_tools import _bundled
from custom_components.ha_mcp_tools.bundled_server import bundled_module

# The bundled OpenTelemetry looks its providers up through this module.
found = bundled_module("opentelemetry.util._importlib_metadata").entry_points()
prefix = _bundled.__name__ + "."
private = {dist.name for dist in distributions(path=_bundled.__path__)}
bundled = [ep for ep in found if ep.value.startswith(prefix)]
others = [ep for ep in found if not ep.value.startswith(prefix)]
# The bundle's own providers load from the private copy.
context = next(ep for ep in bundled if ep.group == "opentelemetry_context")
assert context.load().__module__.startswith(prefix)
# Every other installed package keeps its plugins, and no public twin leaks in.
assert others and all(ep.dist.name not in private for ep in others)
assert {(ep.group, ep.name) for ep in others} == {
    (ep.group, ep.name)
    for ep in entry_points()
    if ep.dist and ep.dist.name not in private
}
"""
    subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
        timeout=90,
    )


# -- the session store beside another integration's type checks --------------


def test_session_store_loads_with_only_the_bundled_beartype():
    probe = """
import sys
from custom_components.ha_mcp_tools.bundled_server import prepare_server

prepare_server()
sys.modules["beartype"] = None
from custom_components.ha_mcp_tools._bundled.key_value.aio.adapters.pydantic import PydanticAdapter
"""
    subprocess.run(
        [sys.executable, "-c", probe],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
    )


@pytest.mark.parametrize("order", ["other-first", "embedded-first"])
def test_integrations_keep_their_runtime_type_checks(tmp_path, order):
    other = tmp_path / "other_integration"
    other.mkdir()
    (other / "__init__.py").write_text(
        "from beartype.claw import beartype_this_package\nbeartype_this_package()\n"
    )
    (other / "tools.py").write_text("def echo(value: int) -> int:\n    return value\n")
    probe = """
import asyncio
import sys
from importlib import import_module

import pytest
from custom_components.ha_mcp_tools.bundled_server import prepare_server

prepare_server()
sys.path.insert(0, sys.argv[1])
packages = ["other_integration", "custom_components.ha_mcp_tools._bundled.key_value.aio"]
for package in packages if sys.argv[2] == "other-first" else reversed(packages):
    import_module(package)

# Delay both imports until both integrations have enabled their respective hooks.
from other_integration.tools import echo
from beartype.roar import BeartypeCallHintParamViolation
from custom_components.ha_mcp_tools._bundled.key_value.aio.stores.memory import MemoryStore

with pytest.raises(BeartypeCallHintParamViolation):
    echo("invalid")
with pytest.warns(UserWarning, match="collection"):
    asyncio.run(MemoryStore().setup_collection(collection=10))
"""
    subprocess.run(
        [sys.executable, "-c", probe, str(tmp_path), order],
        cwd=Path(__file__).resolve().parents[3],
        check=True,
    )
