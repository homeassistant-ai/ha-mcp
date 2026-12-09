"""The embedded no-stomp guard's verdict on what an install changed.

On a lane older than the Core the caps follow (stable while they follow a
beta), the eager install moves image packages to that Core's versions; the
guard expects exactly those moves and fails on any other.
"""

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


def test_a_dotted_name_moved_to_its_cap_is_expected(guard: ModuleType) -> None:
    """pip lists ``jaraco.classes``; the caps name it ``jaraco-classes``."""
    caps = guard.image_caps.pyproject_caps(
        '# ha-image-caps:start\n"jaraco.classes<=3.4.0",\n# ha-image-caps:end'
    )
    before = guard.parse_freeze("jaraco.classes==3.3.1\n")
    after = guard.parse_freeze("jaraco.classes==3.4.0\n")
    guard.assert_image_packages_kept(
        before, after, {}, context="preinstall", expected=caps
    )


def test_a_move_down_to_the_caps_core_is_expected(guard: ModuleType) -> None:
    """Core 2026.11's betas shipped httpcore2 2.14.0 under 2026.10's 2.16.0,
    and httpx2, which those betas pin exactly, went down with it."""
    before = {"httpcore2": "2.16.0", "httpx2": "2.16.0"}
    after = {"httpcore2": "2.14.0", "httpx2": "2.14.0"}
    guard.assert_image_packages_kept(
        before, after, {}, context="preinstall", expected=after
    )


@pytest.mark.parametrize(
    "moves",
    [{}, {"uvicorn": "0.56.0"}],
    ids=["caps-follow-this-core", "past-the-cap"],
)
def test_any_other_move_of_an_image_package_fails(
    guard: ModuleType, moves: dict[str, str]
) -> None:
    with pytest.raises(AssertionError, match="replaced packages"):
        guard.assert_image_packages_kept(
            {"uvicorn": "0.55.0"},
            {"uvicorn": "0.57.0"},
            {},
            context="preinstall",
            expected=moves,
        )
