"""Apply the bundled beartype loader only to its own opted-in Python modules."""

from __future__ import annotations

import sys
from collections.abc import Buffer, Sequence
from importlib.abc import MetaPathFinder
from importlib.machinery import ModuleSpec, PathFinder, SourceFileLoader
from types import ModuleType

from . import _bundled

_PREFIX = f"{_bundled.__name__}."


class BundledSourceLoader(SourceFileLoader):
    """Keep instrumented bytecode separate without patching importlib's cache function.

    Bundled beartype reaches this class and the two functions below through the
    generator's rewrites of its import hook (``scripts/bundle_imports.py``).
    """

    def get_data(self, path: str) -> bytes:
        if path.endswith(".pyc"):
            path += ".beartype"
        return super().get_data(path)

    def set_data(self, path: str, data: Buffer, *, _mode: int = 0o666) -> None:
        super().set_data(path + ".beartype", data, _mode=_mode)


class _BundledFinder(MetaPathFinder):
    def __init__(self) -> None:
        from ._bundled.beartype.claw._importlib._clawimpload import (
            BeartypeSourceFileLoader,
        )
        from ._bundled.beartype.claw._package.clawpkgtrie import (
            get_package_conf_or_none,
        )

        self._configuration = get_package_conf_or_none
        self._loader = BeartypeSourceFileLoader

    def find_spec(
        self,
        fullname: str,
        path: Sequence[str] | None,
        target: ModuleType | None = None,
    ) -> ModuleSpec | None:
        if not fullname.startswith(_PREFIX) or self._configuration(fullname) is None:
            return None
        spec = PathFinder.find_spec(fullname, path, target)
        if spec and spec.origin and isinstance(spec.loader, SourceFileLoader):
            spec.loader = self._loader(fullname, spec.origin)
        return spec


_finder: _BundledFinder | None = None


def add_beartype_pathhook() -> None:
    """Take precedence over public path hooks only for private, opted-in modules."""
    global _finder
    if _finder is None:
        _finder = _BundledFinder()
        sys.meta_path.insert(sys.meta_path.index(PathFinder), _finder)


def remove_beartype_pathhook() -> None:
    """Remove the private finder."""
    global _finder
    if _finder is not None:
        sys.meta_path.remove(_finder)
        _finder = None
