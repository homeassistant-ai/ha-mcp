"""Load the shipped wheels into the integration's private package path."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import subprocess
import sys
import sysconfig
import tempfile
import threading
import zlib
from atexit import register as register_exit_callback
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from importlib import import_module
from importlib.metadata import (
    Distribution,
    EntryPoint,
    EntryPoints,
    PackageNotFoundError,
    distributions,
    entry_points,
)
from pathlib import Path
from types import ModuleType
from zipfile import BadZipFile, ZipFile
from zipimport import zipimporter

from . import _bundled
from .const import BUNDLED_SERVER_VERSION
from .native_bundle import native_directory

BUNDLE = Path(__file__).parent / "bundle"
RUNTIME_CONFIG_MODULE = f"{_bundled.__name__}.ha_mcp.runtime_config"
# Git's tree id of the ``src/ha_mcp`` this process's server was built from; a
# download before the restart changes the archive on disk, not this.
RUNNING_SERVER_SOURCE: str | None = None
_LOCK = threading.Lock()


class BundleStorageError(ImportError):
    """The bundle is intact but this host gave it nowhere to unpack."""


def _extract(wheels: list[Path], destination: Path) -> None:
    """Overlay rewritten imports only for members of the selected wheels."""
    overlay = BUNDLE / "private-imports.zip"
    source = overlay
    try:
        with ZipFile(overlay) as changes:
            rewritten = set(changes.namelist())
            for wheel_path in wheels:
                source = wheel_path
                with ZipFile(wheel_path) as wheel:
                    for member in wheel.namelist():
                        archive, source = (
                            (changes, overlay)
                            if member in rewritten
                            else (wheel, wheel_path)
                        )
                        try:
                            archive.extract(member, destination)
                        except OSError as err:
                            raise BundleStorageError(
                                f"Could not write {member} to {destination}: {err}"
                            ) from err
    except BundleStorageError:
        raise
    except (OSError, BadZipFile, RuntimeError, UnicodeDecodeError, zlib.error) as err:
        raise ImportError(f"Could not read {source.name}: {err}") from err


def private_distribution(name: str) -> Distribution:
    """Look up metadata in the bundle without advertising it to Core's installer."""
    for directory in _bundled.__path__:
        for path in Path(directory).glob(f"{name.replace('-', '_')}-*.dist-info"):
            return Distribution.at(path)
    raise PackageNotFoundError(name)


def private_entry_points() -> EntryPoints:
    """Resolve bundled providers privately and preserve explicit external plugins."""
    private = {dist.name: dist for dist in distributions(path=_bundled.__path__)}
    external = [ep for ep in entry_points() if ep.dist and ep.dist.name not in private]
    bundled = (
        EntryPoint(
            name=ep.name, group=ep.group, value=f"{_bundled.__name__}.{ep.value}"
        )
        for dist in private.values()
        for ep in dist.entry_points
    )
    return EntryPoints([*external, *bundled])


def bundled_module(name: str) -> ModuleType:
    """Import a dependency from the fully extracted private runtime."""
    prepare_server()
    return import_module(f"{_bundled.__name__}.{name}")


def server_module(name: str) -> ModuleType:
    """Load an embedded server module from the integration's private package."""
    return bundled_module(f"ha_mcp.{name}")


def running_server_source() -> str | None:
    """Git's tree id of the ``src/ha_mcp`` this process's server was built from."""
    return RUNNING_SERVER_SOURCE


def import_embedded_fastmcp() -> None:
    """Disable FastMCP's own logging setup only as it initializes its settings."""
    key = "FASTMCP_LOG_ENABLED"
    previous = os.environ.get(key)
    os.environ[key] = "false"
    try:
        import_module(f"{_bundled.__name__}.ha_mcp._vendor.fastmcp")
    finally:
        if previous is None:
            del os.environ[key]
        else:
            os.environ[key] = previous


@contextmanager
def embedded_sdk_log_level(level: str | None) -> Iterator[None]:
    """Apply an explicit SDK verbosity for the lifetime of one server entry."""
    if level is None:
        yield
        return

    fastmcp_server = server_module("_vendor.fastmcp.server.server")
    streamable_http = server_module("_vendor.mcp.server.streamable_http")
    roots = (
        logging.getLogger(fastmcp_server.logger.name.removesuffix(".server.server")),
        logging.getLogger(
            streamable_http.logger.name.removesuffix(".server.streamable_http")
        ),
    )
    previous = [logger.level for logger in roots]
    for logger in roots:
        logger.setLevel(level)
    try:
        yield
    finally:
        for logger, prior in zip(roots, previous, strict=True):
            if logger.level == logging.getLevelNamesMapping()[level]:
                logger.setLevel(prior)


@cache
def _publish(
    group: str, wheels: tuple[Path, ...], native: tuple[Path, ...] = ()
) -> None:
    """Unpack one wheel group and keep it alive until interpreter shutdown.

    Checks the server wheel's version, opens the native directory and only then
    extends the private package path, so a failed attempt publishes nothing.
    Failures are not cached: a reload tries again.
    """
    with ExitStack() as lifetime:
        try:
            pure = lifetime.enter_context(
                tempfile.TemporaryDirectory(prefix=f"ha_mcp_tools_{group}-")
            )
        except OSError as err:
            raise BundleStorageError(
                f"Could not create a temporary bundle directory: {err}"
            ) from err
        _extract(list(wheels), Path(pure))
        if group == "server":
            # Marketplace can replace the files while Core still has the
            # previous component loaded and has yet to start its server.
            server = next(iter(distributions(name="ha-mcp", path=[pure])), None)
            version = server.version if server else None
            if not version:
                raise ImportError("Bundled server wheel contains no version")
            if version != BUNDLED_SERVER_VERSION:
                raise LoadedVersionMismatch(
                    f"The loaded component expects server {BUNDLED_SERVER_VERSION}, "
                    f"but the bundled wheel contains {version}. "
                    "Restart Home Assistant to load the installed component."
                )
        paths = [pure]
        if native:
            # Core installs the component at <config>/custom_components/ha_mcp_tools.
            # HAOS mounts the system temporary directory noexec.
            root = BUNDLE.parents[2] / ".cache" / "ha_mcp_tools"
            try:
                stage = lifetime.enter_context(native_directory(root))
            except OSError as err:
                raise BundleStorageError(
                    f"Could not open native bundle directory {root}: {err}"
                ) from err
            _extract(list(native), Path(stage))
            paths.append(stage)
        _bundled.__path__.extend(paths)
        register_exit_callback(lifetime.pop_all().close)


def prepare_component() -> None:
    """Load the small runtime used by the component without a server entry."""
    wheels = []
    for name in ("ruamel_yaml", "voluptuous_openapi", "packaging"):
        matches = list((BUNDLE / "common").glob(f"{name}-*.whl"))
        if len(matches) != 1:
            raise ImportError(
                f"Expected one bundled {name} wheel, found {len(matches)}"
            )
        wheels.extend(matches)
    with _LOCK:
        _publish("component", tuple(wheels))


def verify_private_modules() -> None:
    """Refuse to serve when a loaded private module came from outside our bundle."""
    prefix = f"{_bundled.__name__}."
    roots = tuple(Path(path) for path in _bundled.__path__)
    for name, module in sys.modules.copy().items():
        if not name.startswith(prefix) or module is None:
            continue
        spec = getattr(module, "__spec__", None)
        origin = getattr(spec, "origin", None)
        if spec is not None and spec.name == name:
            # embedded_read_only loads this one straight from server.whl, so the
            # Read Only switch works before anything is unpacked.
            if (
                name == RUNTIME_CONFIG_MODULE
                and isinstance(spec.loader, zipimporter)
                and origin
                == str(BUNDLE / "server.whl" / "ha_mcp" / "runtime_config.py")
            ):
                continue
            if origin is None and spec.submodule_search_locations is not None:
                if all(
                    any(Path(loc).is_relative_to(root) for root in roots)
                    for loc in spec.submodule_search_locations
                ):
                    continue
            elif origin and any(Path(origin).is_relative_to(root) for root in roots):
                continue
        raise ImportError(
            f"The bundled module {name} was shadowed by {origin or module!r}"
        )


class CoreAliasProbeError(RuntimeError):
    """Core's import aliases could not be checked on this startup attempt."""


@cache
def _core_import_aliases() -> dict[str, tuple[str, str]]:
    """Observe Core's imports before any custom integration can replace them."""
    probe = """
import json
import logging
import sys
before = set(sys.modules)
import homeassistant
aliases = {}
for name in sys.modules.keys() - before:
    module = sys.modules[name]
    spec = getattr(module, "__spec__", None)
    if ("." not in name and spec and spec.origin and spec.name != name
            and sys.modules.get(spec.name) is module):
        aliases[name] = (spec.name, spec.origin)
print(json.dumps(aliases))
"""
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", probe],
            capture_output=True,
            check=True,
            text=True,
            timeout=30,
        )
        return {
            name: (canonical, origin)
            for name, (canonical, origin) in json.loads(result.stdout).items()
        }
    except (OSError, subprocess.SubprocessError, ValueError) as err:
        stderr = str(getattr(err, "stderr", None) or "").strip().splitlines()
        detail = f"{type(err).__name__}: {stderr[-1]}" if stderr else type(err).__name__
        raise CoreAliasProbeError(
            f"Could not identify Home Assistant's import aliases ({detail}). "
            "Reload the integration to retry the check."
        ) from err


class LoadedVersionMismatch(ImportError):
    """Core still holds a different version of the distribution installed on disk."""


def _versions_differ(loaded: str, installed: str) -> bool:
    """certifi's module says ``2026.07.22`` where its metadata says ``2026.7.22``."""
    from ._bundled.packaging.version import InvalidVersion, Version

    try:
        return bool(Version(loaded) != Version(installed))
    except InvalidVersion:
        return False


def verify_shared_distribution(dist: Distribution) -> None:
    """Check imports already loaded by Core against the distribution we will use."""
    directory = Path(str(dist.locate_file("")))
    if str(directory) in _bundled.__path__:
        return
    for member in dist.files or ():
        if len(member.parts) == 2 and member.name == "__init__.py":
            name = member.parts[0]
        elif len(member.parts) == 1 and member.suffix == ".py":
            name = member.stem
        else:
            continue
        module = sys.modules.get(name)
        if module is None:
            continue
        origin = getattr(module, "__file__", None)
        expected = directory / member
        if alias := _core_import_aliases().get(name):
            canonical_name, file = alias
            if sys.modules.get(canonical_name) is not module:
                raise ImportError(f"{name} no longer refers to Core's {canonical_name}")
            expected = Path(file)
        if not origin or Path(origin).resolve() != expected.resolve():
            raise ImportError(f"{name} was loaded from {origin}, expected {expected}")
        loaded_version = vars(module).get("__version__")
        if (
            not alias
            and name == dist.name.lower().replace("-", "_")
            and isinstance(loaded_version, str)
            and _versions_differ(loaded_version, dist.version)
        ):
            raise LoadedVersionMismatch(
                f"Core loaded {name} {loaded_version}, but {dist.version} is installed"
            )


def prepare_server() -> None:
    """Publish a complete private runtime once, after all files are extracted."""
    with _LOCK:
        _server_runtime()


def _wheel_group(directory: str, inventory: list[str]) -> tuple[Path, ...]:
    wheels = tuple(
        BUNDLE / name for name in inventory if name.startswith(f"{directory}/")
    )
    for path in (BUNDLE / directory).glob("*.whl"):
        if path not in wheels:
            raise ImportError(f"Bundled wheels.json omits {directory}/{path.name}")
    return wheels


@cache
def _server_runtime() -> None:
    """Validate the inventory, then publish the server with this platform's wheels.

    Native wheels ship for the official images' musl interpreters only.
    """
    try:
        index = (BUNDLE / "wheels.json").read_text(encoding="utf-8")
        inventory = json.loads(index)
    except (OSError, ValueError) as err:
        raise ImportError(f"Could not read bundled wheels.json: {err}") from err
    if not isinstance(inventory, list) or not all(
        isinstance(p, str) for p in inventory
    ):
        raise ImportError("Bundled wheels.json must contain a list of wheel paths")
    wheels = (BUNDLE / "server.whl", *_wheel_group("common", inventory))
    native_wheels: tuple[Path, ...] = ()
    abi = sysconfig.get_config_var("SOABI") or ""
    if abi.endswith("-linux-musl"):
        native = f"cp{sys.version_info.major}{sys.version_info.minor}-musl-{platform.machine()}"
        if not (BUNDLE / native).is_dir():
            raise ImportError(f"The component has no native wheels for {abi}")
        native_wheels = _wheel_group(native, inventory)
    # A partial download can omit both a wheel and its row. Check the index
    # against the overlay before the dependency audit attributes it to Core.
    try:
        with ZipFile(BUNDLE / "private-imports.zip") as overlay:
            digest = hashlib.sha256(index.encode()).hexdigest().encode()
            recorded = overlay.comment.split()
            if recorded[:1] != [digest]:
                raise ImportError(
                    "Bundled wheels.json does not match private-imports.zip"
                )
    except (OSError, BadZipFile, UnicodeDecodeError) as err:
        raise ImportError(f"Could not read private-imports.zip: {err}") from err
    _publish("server", wheels, native_wheels)
    global RUNNING_SERVER_SOURCE
    if len(recorded) > 1:
        RUNNING_SERVER_SOURCE = recorded[1].decode("ascii", "replace")
