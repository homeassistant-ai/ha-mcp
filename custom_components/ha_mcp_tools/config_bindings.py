"""The folders configuration.yaml binds to packages.

Read structurally with a SafeLoader that follows ``!include``, keeps each
``!include_dir_*named`` folder as a marker and drops every other HA tag, so the
bindings are found without resolving secrets and before a bound file exists.
Core resolves an include against the file that declares it, so each folder is
recorded as an absolute path from that file.
"""

from __future__ import annotations

import os
from typing import Any

import yaml  # type: ignore[import-untyped]
from homeassistant.const import CONF_PACKAGES
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN


class _PackagesDir(str):
    """Marker for the folder of an ``!include_dir_*named``."""

    named: bool  # !include_dir_named: Core names each item after its file


def _source(loader: yaml.Loader) -> str:
    """The file ``loader`` reads, or "" for a stream without one."""
    name = getattr(loader, "name", "")
    return name if isinstance(name, str) and not name.startswith("<") else ""


def _capture_dir(loader: yaml.Loader, node: yaml.nodes.Node) -> _PackagesDir:
    folder = _PackagesDir(
        os.path.join(os.path.dirname(_source(loader)), str(node.value))
    )
    folder.named = node.tag == "!include_dir_named"
    return folder


def _load(path: str, depth: int, opened: list[str] | None) -> Any:
    """Read ``path`` structurally; ``opened`` collects every file read."""
    with open(path, encoding="utf-8") as handle:
        loader = _BindingsLoader(handle)
        loader._include_depth = depth
        # Same list object, so a nested include lands in one signature.
        loader._opened = opened
        try:
            return loader.get_single_data()
        finally:
            loader.dispose()


def _follow_include(loader: yaml.Loader, node: yaml.nodes.Node) -> Any:
    """Follow ``!include`` so a section split into another file is still seen.

    Depth-guarded and best-effort: a target that cannot be read is None.
    """
    depth = getattr(loader, "_include_depth", 0)
    source = _source(loader)
    if depth >= 8 or not source:
        return None
    path = os.path.join(os.path.dirname(source), str(node.value))
    # Recorded before the open, and even when it fails: the cache keys on these
    # files' mtimes, so creating a missing target later invalidates it.
    opened = getattr(loader, "_opened", None)
    if opened is not None:
        opened.append(path)
    try:
        return _load(path, depth + 1, opened)
    except OSError, yaml.YAMLError:
        return None


def _ignore_unknown_tag(
    loader: yaml.Loader, tag_suffix: str, node: yaml.nodes.Node
) -> None:
    """Drop any other HA tag (``!secret``, ``!env_var``, ...): only the bound
    sections' structure is read."""
    return None


class _BindingsLoader(yaml.SafeLoader):
    """SafeLoader that captures include-dir folders, follows ``!include``,
    and ignores every other HA tag."""


_BindingsLoader.add_constructor("!include_dir_named", _capture_dir)
_BindingsLoader.add_constructor("!include_dir_merge_named", _capture_dir)
_BindingsLoader.add_constructor("!include", _follow_include)
_BindingsLoader.add_multi_constructor("!", _ignore_unknown_tag)


def _section(data: Any, domain: str, key: str) -> Any:
    conf = data.get(domain) if isinstance(data, dict) else None
    return conf.get(key) if isinstance(conf, dict) else None


def _package_folders(data: Any) -> set[_PackagesDir]:
    bound = _section(data, HOMEASSISTANT_DOMAIN, CONF_PACKAGES)
    markers = list(bound.values()) if isinstance(bound, dict) else [bound]
    return {marker for marker in markers if isinstance(marker, _PackagesDir)}


def _read(config_path: str) -> tuple[frozenset[_PackagesDir], list[str]]:
    opened: list[str] = [config_path]
    try:
        data = _load(config_path, 0, opened)
    except OSError, yaml.YAMLError:
        return frozenset(), opened
    return frozenset(_package_folders(data)), opened


def _mtime_sig(paths: list[str]) -> tuple[tuple[str, int], ...]:
    """Stamp each path with its mtime, or -1 when it does not exist: a target
    missing today and created tomorrow changes the signature."""
    sig: list[tuple[str, int]] = []
    for path in paths:
        try:
            sig.append((path, os.stat(path).st_mtime_ns))
        except OSError:
            sig.append((path, -1))
    return tuple(sig)


# config_path -> (signature of the files and folders last read, bindings).
# Module-level: HA runs one config dir per process. Concurrent first callers
# may each parse once before the entry lands, which is bounded and self-healing.
_CACHE: dict[str, tuple[tuple[tuple[str, int], ...], frozenset[_PackagesDir]]] = {}


def package_folders(config_path: str) -> frozenset[_PackagesDir]:
    """The absolute folders configuration.yaml binds packages from, read again
    only when one of the files it was read from changed. Blocking (stats files): call it in an
    executor. A file operation resolves the bindings each time, and a glob
    resolves them once per matched file."""
    cached = _CACHE.get(config_path)
    if cached is not None:
        signature, found = cached
        if _mtime_sig([path for path, _ in signature]) == signature:
            return found
    found, opened = _read(config_path)
    _CACHE[config_path] = (_mtime_sig(opened), found)
    return found
