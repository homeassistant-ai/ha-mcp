"""Persistent Read Only Mode state for the embedded server switch.

The implementation lives in a dependency-light server module. This component
loads that one file directly rather than importing :mod:`ha_mcp`, whose eager
package import belongs exclusively to the embedded worker thread.
"""

from __future__ import annotations

import importlib.util
import sys
import threading
import zlib
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType
from zipimport import zipimporter

from . import bundled_server
from .bundled_server import RUNTIME_CONFIG_MODULE
from .const import SERVER_CONFIG_SUBDIR

__all__ = (
    "ReadOnlyStateError",
    "embedded_config_dir",
    "load_runtime_config",
    "read_only_mode",
    "set_read_only_mode",
)

_SET_READ_ONLY_MODE = "set_read_only_mode"
_RUNTIME_LOCK = threading.Lock()


class ReadOnlyStateError(ValueError):
    """The server's Read Only Mode state cannot be safely read or changed."""


def _runtime_config() -> ModuleType:
    """Load the server's dependency-light helper without importing its package."""
    with _RUNTIME_LOCK:
        loaded = sys.modules.get(RUNTIME_CONFIG_MODULE)
        if loaded is not None:
            return loaded

        try:
            package = bundled_server.BUNDLE / "server.whl" / "ha_mcp"
            spec = zipimporter(str(package)).find_spec(RUNTIME_CONFIG_MODULE)
        except (ImportError, OSError, ValueError, zlib.error) as err:
            raise ReadOnlyStateError(
                f"the bundled server wheel is unreadable: {err}"
            ) from err
        if spec is None or spec.loader is None:
            raise ReadOnlyStateError(
                "the bundled server wheel has no runtime configuration helper"
            )
        module = importlib.util.module_from_spec(spec)
        sys.modules[RUNTIME_CONFIG_MODULE] = module
        try:
            spec.loader.exec_module(module)
        except Exception as err:
            if sys.modules.get(RUNTIME_CONFIG_MODULE) is module:
                sys.modules.pop(RUNTIME_CONFIG_MODULE, None)
            raise ReadOnlyStateError(
                f"could not load runtime configuration from {spec.origin}: {err}"
            ) from err
        return module


def load_runtime_config() -> None:
    """Load the helper before the server starts, so a damaged wheel stops it."""
    _runtime_config()


def _translate_error(runtime: ModuleType, err: Exception) -> ReadOnlyStateError:
    error_type = getattr(runtime, "FeatureFlagStateError", ())
    if isinstance(err, error_type):
        return ReadOnlyStateError(str(err))
    raise err


def read_only_mode(config_dir: Path, environ: Mapping[str, str] | None = None) -> bool:
    """Resolve Read Only Mode with the server's canonical rules."""
    runtime = _runtime_config()
    try:
        return bool(runtime.read_only_mode(config_dir, environ))
    except Exception as err:
        raise _translate_error(runtime, err) from err


def set_read_only_mode(config_dir: Path, enabled: bool) -> None:
    """Persist Read Only Mode with the server's canonical rules."""
    runtime = _runtime_config()
    try:
        getattr(runtime, _SET_READ_ONLY_MODE)(config_dir, enabled)
    except Exception as err:
        raise _translate_error(runtime, err) from err


def embedded_config_dir(config_dir: str) -> Path:
    """Return the embedded server's persistent data directory."""
    return Path(config_dir) / SERVER_CONFIG_SUBDIR
