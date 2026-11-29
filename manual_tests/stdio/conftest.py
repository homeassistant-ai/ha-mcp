"""Reuse unit-test isolation after Core loads so its fixture overrides take effect."""

from tests.src.unit.conftest import pytest_plugins as unit_dependencies

pytest_plugins = [
    *unit_dependencies,
    "tests.src.unit.conftest",
    "tests.src.timed_out_task",
]
