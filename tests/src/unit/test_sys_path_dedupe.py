"""A test module that puts a folder in front of ``sys.path`` does not make
every later ``hass`` scan the custom integrations once per extra copy."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_REPO = Path(__file__).resolve().parents[3]

_PREPENDS = """
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent / "scripts"))


def test_prepends():
    pass
"""

_SCANS = """
import custom_components


def test_scans_each_folder_once():
    folders = list(custom_components.__path__)
    assert len(folders) == len(set(folders)), folders
"""


def test_a_module_that_prepends_a_folder_leaves_one_custom_components_entry(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each repeated entry makes Core list the custom integrations and read
    their manifests once more in every test that sets up Home Assistant."""
    monkeypatch.setenv("PYTHONPATH", str(_REPO))
    pytester.makeconftest('pytest_plugins = ["tests.sys_path_dedupe"]\n')
    pytester.mkdir("custom_components").joinpath("demo").mkdir()
    pytester.mkdir("scripts")
    # Pytest's prepend import mode puts the test folder back in front when
    # ``test_b`` is imported after ``test_a`` moved it.
    pytester.makepyfile(
        test_a=_PREPENDS, test_b="def test_b():\n    pass\n", test_c=_SCANS
    )
    # The inner run's directory has no ``pyproject.toml``, so it repeats the
    # entry points the repository's own configuration turns off.
    result = pytester.runpytest_subprocess(
        "-p",
        "no:pytest_homeassistant",
        "-p",
        "no:respx",
        "-p",
        "no:randomly",
        "-p",
        "no:cacheprovider",
    )
    result.assert_outcomes(passed=3)
