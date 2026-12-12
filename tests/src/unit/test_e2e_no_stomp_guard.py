"""The embedded install must preserve every package already in the image."""

from __future__ import annotations

import importlib
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """The E2E module, with ``tests/`` on the path as in the E2E run."""
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2]))
    return importlib.import_module(
        "tests.src.e2e.workflows.embedded.test_embedded_no_stomp"
    )


@pytest.mark.parametrize("new", ["3.2.0", "3.4.0"])
def test_any_version_change_fails(guard: ModuleType, new: str) -> None:
    before = guard.parse_freeze("jaraco.classes==3.3.1\n")
    after = guard.parse_freeze(f"jaraco-classes=={new}\n")
    with pytest.raises(AssertionError, match="replaced packages"):
        guard.assert_image_packages_kept(before, after, {}, context="install")


def test_removing_an_image_package_fails(guard: ModuleType) -> None:
    with pytest.raises(AssertionError, match="GONE"):
        guard.assert_image_packages_kept(
            {"uvicorn": "0.56.0"}, {}, {}, context="install"
        )
