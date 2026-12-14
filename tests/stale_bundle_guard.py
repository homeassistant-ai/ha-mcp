"""Fail a test that runs the component's bundled server from a stale build.

A test that starts the embedded server imports it from the component's
``bundle/server.whl``, which ``scripts/bundle_component.py`` builds from
``src/ha_mcp``. Git ignores the build, so after an edit to ``src/ha_mcp`` or a
change to ``wheels.json`` such a test runs the earlier code and nothing says
so. The build records what it was built from in ``private-imports.zip``'s
comment: the digest of ``wheels.json``, then the tree id of ``src/ha_mcp``.

Every load of the server goes through the loader's ``_server_runtime``. The
first test in a process that loads it compares that record with the checkout,
and the test fails at teardown when they differ, with the command that
rebuilds the bundle. A session that never loads the server never reads git.
"""

from __future__ import annotations

import hashlib
import sys
from collections.abc import Callable, Generator
from functools import cache
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pytest

BUNDLE = Path(__file__).resolve().parents[1] / "custom_components/ha_mcp_tools/bundle"
GATEWAY = "custom_components.ha_mcp_tools.bundled_server"
_REBUILD = "uv run python scripts/bundle_component.py --check --archives build"
_WATCHED = "_stale_bundle_guard_watched"
# The loader's one gateway: every prepare_server call, by any import, calls it.
_RUNTIME = "_server_runtime"


def checkout_source() -> str:
    """The tree id the build records for this checkout's ``src/ha_mcp``."""
    from scripts.bundle_component import server_source

    return server_source()


def bundle_problem(bundle: Path, source: Callable[[], str]) -> str | None:
    """How the bundle in ``bundle`` differs from the checkout, or None."""
    try:
        # Hashed as the loader hashes it (bundled_server._server_runtime).
        index = (bundle / "wheels.json").read_text(encoding="utf-8")
        with ZipFile(bundle / "private-imports.zip") as overlay:
            recorded = overlay.comment.decode("ascii", "replace").split()
    except OSError, BadZipFile:
        return "is not built"
    if not (bundle / "server.whl").is_file():
        return "is not built"
    if recorded[:1] != [hashlib.sha256(index.encode()).hexdigest()]:
        return "was built for another wheels.json"
    if recorded[1:2] != [source()]:
        return "was built from another src/ha_mcp"
    return None


@cache
def _problem() -> str | None:
    return bundle_problem(BUNDLE, checkout_source)


class _Loads:
    seen = False


def _watch_loader() -> None:
    """Note each load of the real bundle by the loader the tests import."""
    loader = sys.modules.get(GATEWAY)
    if loader is None or getattr(getattr(loader, _RUNTIME), _WATCHED, False):
        return
    real = getattr(loader, _RUNTIME)

    def watched() -> None:
        # A test that points the loader at its own bundle builds that one.
        if Path(loader.BUNDLE).resolve() == BUNDLE.resolve():
            _Loads.seen = True
        real()

    setattr(watched, _WATCHED, True)
    setattr(loader, _RUNTIME, watched)


def pytest_collection_finish(session: pytest.Session) -> None:
    _watch_loader()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item: pytest.Item) -> None:
    _watch_loader()
    _Loads.seen = False


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(
    item: pytest.Item, nextitem: pytest.Item | None
) -> Generator[None]:
    result = yield
    if _Loads.seen and (problem := _problem()):
        pytest.fail(
            f"The test ran the component's bundled server, and {BUNDLE} "
            f"{problem}, so it ran other code than this checkout's. "
            f"Rebuild it: {_REBUILD}",
            pytrace=False,
        )
    return result
