"""The bake reloads Supervisor's store only for an app Supervisor does not
list: a reload pulls every repository again, and a hung fetch stalls it."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from tests.haos_image_build.build_image import (
    HAWebSocket,
    OAuthCredentials,
    WSCommandError,
    main,
)
from tests.haos_image_build.store_calls import add_repository, ensure_listed

_REPO = "https://github.com/homeassistant-ai/ha-mcp"
_LOOKUP = call("/store/addons/local_ha_mcp_dev", method="get", timeout=30.0)
_RELOAD = call("/store/reload", method="post", timeout=120.0)


def _ws(*answers: Any) -> Any:
    ws = HAWebSocket(
        "http://127.0.0.1:18123",
        OAuthCredentials(access_token="access", refresh_token="refresh"),
    )
    ws.supervisor_api = Mock(side_effect=answers)  # type: ignore[method-assign]
    return ws


def test_a_listed_app_is_installed_without_a_reload() -> None:
    ws = _ws({"slug": "local_ha_mcp_dev"})

    ensure_listed(ws, "local_ha_mcp_dev")

    assert ws.supervisor_api.call_args_list == [_LOOKUP]


def test_an_unlisted_app_reloads_the_store() -> None:
    ws = _ws(WSCommandError("App does not exist", code="not_found"), {})

    ensure_listed(ws, "local_ha_mcp_dev")

    assert ws.supervisor_api.call_args_list == [_LOOKUP, _RELOAD]


def test_a_stalled_reload_logs_the_supervisor_log_tail(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ws = _ws(WSCommandError("App does not exist", code="not_found"), TimeoutError())
    resp = MagicMock()
    resp.__enter__.return_value.read.return_value = b"Update app ... from github"

    with (
        patch(
            "tests.haos_image_build.supervisor_logs.urllib.request.urlopen",
            return_value=resp,
        ),
        pytest.raises(TimeoutError),
    ):
        ensure_listed(ws, "local_ha_mcp_dev")

    assert "Update app ... from github" in caplog.text


def test_a_repository_haos_already_ships_counts_as_added() -> None:
    ws = _ws(
        WSCommandError(f"Can't add {_REPO}, already in the store", code="unknown_error")
    )

    add_repository(ws, _REPO)

    assert ws.supervisor_api.call_count == 1


def test_a_stalled_clone_builds_the_image_once_more_on_a_fresh_disk(
    tmp_path: Path,
) -> None:
    """Supervisor has no timeout on the clone, so the add never answered and
    the bake failed (PR #3557)."""
    disk = tmp_path / "haos-test-image.qcow2"
    disks_found: list[bool] = []

    def build(_work_dir: Path, _output: Path) -> None:
        disks_found.append(disk.is_file())
        disk.touch()
        if len(disks_found) == 1:
            add_repository(_ws(TimeoutError("timed out in 120.0s")), _REPO)

    with (
        patch("tests.haos_image_build.build_image.build", build),
        patch("tests.haos_image_build.build_image.Path.exists", return_value=True),
        patch("tests.haos_image_build.store_calls.log_supervisor_tail"),
    ):
        assert main(["--work-dir", str(tmp_path)]) == 0

    assert disks_found == [False, False]
