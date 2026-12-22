"""Pytest plugin: let threads add loggers while pytest walks the registry.

pytest 9.2.0 attaches its log capture by iterating ``loggerDict.values()``, so a
thread that names its first logger at that moment, such as Core's recorder,
fails the test with "dictionary changed size during iteration". pytest's main
branch iterates a snapshot; remove this plugin with the release that has it.
"""

import logging


class _SnapshotRegistry(dict[str, logging.Logger | logging.PlaceHolder]):
    def values(self) -> list[logging.Logger | logging.PlaceHolder]:  # type: ignore[override]
        return list(super().values())


logging.root.manager.loggerDict = _SnapshotRegistry(logging.root.manager.loggerDict)
