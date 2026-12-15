"""A test that runs the bundled server from a stale build fails and names the
command that rebuilds it.

Git ignores the component's built bundle, so after an edit to ``src/ha_mcp``
or a ``wheels.json`` change, a test that starts the embedded server would run
the earlier code with nothing to say so.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from zipfile import ZipFile

import pytest

pytest_plugins = ["pytester"]

_REPO = Path(__file__).resolve().parents[3]
_CHECKOUT = "f00dfeed"
_INDEX = "[]\n"
_INDEX_DIGEST = hashlib.sha256(_INDEX.encode()).hexdigest()

_CONFTEST = f"""
from pathlib import Path

pytest_plugins = ["tests.stale_bundle_guard"]


def pytest_configure(config):
    import tests.stale_bundle_guard as guard

    guard.BUNDLE = Path(__file__).parent / "bundle"
    guard.GATEWAY = "fake_loader"
    guard.PACKAGE = "fake_loader"
    guard.checkout_source = lambda: "{_CHECKOUT}"
"""

_LOADER = """
from pathlib import Path

BUNDLE = Path(__file__).parent / "bundle"


def _server_runtime():
    pass


def prepare_server():
    _server_runtime()
"""

_TESTS = """
import contextlib
import subprocess
import sys

import fake_loader


def test_runs_the_bundled_server():
    fake_loader.prepare_server()


def test_reads_a_copy_of_the_bundle(tmp_path):
    copy = tmp_path / "server.whl"
    copy.symlink_to(fake_loader.BUNDLE / "server.whl")
    with contextlib.suppress(OSError):
        copy.open("rb").close()


def test_probes_the_bundled_server_in_a_new_process():
    subprocess.run([sys.executable, "-c", "import fake_loader"], check=True)


def test_needs_no_bundle():
    pass
"""


def _bundle(directory: Path, comment: str | None) -> None:
    """A bundle whose overlay records ``comment``; none is built when None."""
    directory.mkdir()
    (directory / "wheels.json").write_text(_INDEX)
    if comment is None:
        return
    (directory / "server.whl").write_bytes(b"")
    with ZipFile(directory / "private-imports.zip", "w") as overlay:
        overlay.comment = comment.encode()


@pytest.mark.parametrize(
    ("comment", "problem"),
    [
        pytest.param(f"{_INDEX_DIGEST} {_CHECKOUT}", None, id="current"),
        pytest.param(
            f"{_INDEX_DIGEST} 0ld50urce",
            "was built from another src/ha_mcp",
            id="old-source",
        ),
        pytest.param(
            f"{'0' * 64} {_CHECKOUT}",
            "was built for another wheels.json",
            id="old-wheels",
        ),
        pytest.param(None, "is not built", id="not-built"),
    ],
)
def test_a_stale_bundle_fails_only_the_tests_that_use_the_build(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    comment: str | None,
    problem: str | None,
) -> None:
    """A test that uses the build while it does not match the checkout (it loads
    the bundled server, opens a copy of a built file, or starts a process that
    loads the server) fails with the rebuild command; a test that never uses
    the build is not affected."""
    monkeypatch.setenv("PYTHONPATH", f"{_REPO}{':'}{pytester.path}")
    _bundle(pytester.path / "bundle", comment)
    pytester.makeconftest(_CONFTEST)
    pytester.makepyfile(fake_loader=_LOADER, test_bundle=_TESTS)
    result = pytester.runpytest_subprocess(
        "-p", "no:pytest_homeassistant", "-p", "no:respx",
        "-p", "no:randomly", "-p", "no:cacheprovider",
    )  # fmt: skip

    if problem is None:
        result.assert_outcomes(passed=4)
        return
    result.assert_outcomes(passed=4, errors=3)
    for test in (
        "test_runs_the_bundled_server",
        "test_reads_a_copy_of_the_bundle",
        "test_probes_the_bundled_server_in_a_new_process",
    ):
        result.stdout.fnmatch_lines(
            [
                f"*ERROR at teardown of {test}*",
                f"*{problem}*scripts/bundle_component.py --check --archives build*",
            ]
        )
