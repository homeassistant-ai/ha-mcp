"""The bake reloads Supervisor's store only for an app Supervisor does not
list: a reload pulls every repository again, and a hung fetch stalls it."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, Mock, call, patch

import pytest

from tests.haos_image_build.build_image import (
    HAWebSocket,
    OAuthCredentials,
    WSCommandError,
)
from tests.haos_image_build.store_calls import ensure_listed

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
