"""Which Home Assistant Core the image gets."""

from __future__ import annotations

import os
import re
import runpy
from pathlib import Path

CORE_VERSION_RE = re.compile(r"^\d{4}\.\d{1,2}\.\d+(?:\.dev\d+|b\d+)?$")


def core_to_install(pin: str) -> str:
    """The Core a beta lane names; otherwise the one the other lanes test, the
    ``pin`` or a newer ``hacs.json`` minimum (``core_to_test``)."""
    constants = Path(__file__).resolve().parents[1] / "test_constants.py"
    tested: str = runpy.run_path(str(constants))["core_to_test"](pin)
    return os.environ.get("HAOS_BUILD_CORE_VERSION", tested)
