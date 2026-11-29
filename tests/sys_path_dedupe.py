"""Remove repeated ``sys.path`` entries once collection has imported every module.

In pytest's default ``prepend`` import mode, importing a test module puts its
package root at ``sys.path[0]`` whenever another entry is there. A test module
that inserts a folder of its own at the front (``scripts/``, for one) therefore
makes the next module import add the repository root again, so after
collection the root is listed once per such module.

``custom_components`` is a namespace package, so its ``__path__`` holds the
repository's folder once per copy of the root. Every test's ``hass`` lists that
folder and reads each manifest in it once per entry
(``homeassistant.loader._get_custom_components``), which makes every test that
sets up Home Assistant slower by the number of copies.
"""

from __future__ import annotations

import sys

import pytest


def pytest_collection_finish(session: pytest.Session) -> None:
    sys.path[:] = list(dict.fromkeys(sys.path))
