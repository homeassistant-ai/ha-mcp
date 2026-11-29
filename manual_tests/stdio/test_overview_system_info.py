"""Manual Local stdio diagnostics."""

from __future__ import annotations

import pytest

from ha_mcp.tools.tools_search import SearchTools
from tests.src.unit._update_check_sources import pypi as pypi
from tests.src.unit.test_overview_system_info import _no_sidecar as _no_sidecar
from tests.src.unit.test_overview_system_info import smart as smart
from tests.src.unit.test_overview_system_info import tools as tools

SIDECAR_URL = "http://127.0.0.1:8099/private_abc/settings"


def _sidecar_running(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "ha_mcp.stdio_settings_sidecar.live_sidecar_url", lambda: SIDECAR_URL
    )


async def test_settings_url_surfaced_when_sidecar_running(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    _sidecar_running(monkeypatch)

    result = await tools.ha_get_overview()

    assert result.get("settings_url") == SIDECAR_URL


async def test_settings_url_omitted_when_no_sidecar(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Strict ``not in``: an empty or null ``settings_url`` on every call
    would hand the user a broken link."""
    _no_sidecar(monkeypatch)

    result = await tools.ha_get_overview()

    assert "settings_url" not in result


async def test_settings_url_survives_fields_projection(
    tools: SearchTools, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An agent that narrows the overview with ``fields=`` can still hand the
    user the settings URL."""
    _sidecar_running(monkeypatch)

    result = await tools.ha_get_overview(fields=["system_info"])

    assert result.get("settings_url") == SIDECAR_URL
    assert "system_info" in result
