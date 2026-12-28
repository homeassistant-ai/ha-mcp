"""An E2E rig image whose pull a registry fails once is pulled again.

A shared runner's pull can fail (``ImageNotFound`` right after "Pulling
image"), which failed every Matter setup. Pulling needs Docker, so the
client is a local double; the pause between rounds is not waited out.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

import docker
import pytest

from tests.src.e2e.utilities import zwave_mock
from tests.test_constants import MATTER_SERVER_IMAGE


def _registry(monkeypatch: pytest.MonkeyPatch, failures: int) -> list[str]:
    """A Docker client whose first ``failures`` pulls fail; returns the pulls."""
    pulls: list[str] = []

    def pull(image: str) -> None:
        pulls.append(image)
        if len(pulls) <= failures:
            raise docker.errors.ImageNotFound(f"No such image: {image}")

    client = SimpleNamespace(images=SimpleNamespace(pull=pull))
    monkeypatch.setattr(zwave_mock.docker, "from_env", lambda: client)
    monkeypatch.setattr(zwave_mock.time, "sleep", lambda seconds: None)
    return pulls


def test_an_image_the_registry_fails_once_is_pulled_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pulls = _registry(monkeypatch, failures=1)

    assert zwave_mock.pulled(MATTER_SERVER_IMAGE) == MATTER_SERVER_IMAGE
    assert pulls == [MATTER_SERVER_IMAGE] * 2


def test_an_image_no_registry_serves_is_named_in_the_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _registry(monkeypatch, failures=10)

    with pytest.raises(RuntimeError, match=re.escape(MATTER_SERVER_IMAGE)):
        zwave_mock.pulled(MATTER_SERVER_IMAGE)
