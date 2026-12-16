"""Running vs installed server version in ``ha_dev_manage_mcp_server(info)`` (#2766).

``server_version`` used to come from the package metadata on disk, so after a
reinstall the running process had not loaded, ``info`` reported the new version
while the old code kept serving.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import server_version
from ha_mcp.tools.tools_bug_report import BugReportTools
from ha_mcp.tools.tools_dev import DevTools


@pytest.fixture
async def dev_tools(hass: HomeAssistant, core_client: HomeAssistantClient) -> DevTools:
    """DevTools on real Core, which holds no ha_mcp_tools server entry."""
    assert await async_setup_component(hass, "config", {})
    return DevTools(core_client)


async def _info(
    monkeypatch: pytest.MonkeyPatch,
    dev_tools: DevTools,
    *,
    installed: str | None,
    embedded: bool = False,
) -> dict[str, Any]:
    monkeypatch.setattr(server_version, "__version__", "8.7.0")
    monkeypatch.setattr(server_version, "detect_installed_version", lambda: installed)
    monkeypatch.setattr(server_version, "is_embedded", lambda: embedded)
    return await dev_tools.ha_dev_manage_mcp_server(action="info")


@pytest.mark.parametrize(
    ("embedded", "restart"), [(True, "Home Assistant"), (False, "the server")]
)
async def test_info_reports_the_running_version_after_an_unloaded_reinstall(
    monkeypatch: pytest.MonkeyPatch, dev_tools: DevTools, embedded: bool, restart: str
) -> None:
    result = await _info(
        monkeypatch, dev_tools, installed="8.7.0.dev3077", embedded=embedded
    )

    data = result["data"]
    assert data["server_version"] == "8.7.0"
    assert data["is_dev_build"] is False
    assert data["installed_version"] == "8.7.0.dev3077"
    assert data["version_mismatch"] is True
    [warning] = result["warnings"]
    assert "8.7.0.dev3077 is installed" in warning
    assert f"restart {restart}" in warning


async def test_info_quiet_when_the_running_version_is_installed(
    monkeypatch: pytest.MonkeyPatch, dev_tools: DevTools
) -> None:
    result = await _info(monkeypatch, dev_tools, installed="8.7.0")

    assert result["data"]["version_mismatch"] is False
    assert "warnings" not in result


async def test_info_says_when_it_could_not_compare(
    monkeypatch: pytest.MonkeyPatch, dev_tools: DevTools
) -> None:
    """A failed probe must neither fail ``info`` nor read as "versions match"."""

    def _broken() -> str:
        raise RuntimeError("metadata read failed")

    monkeypatch.setattr(server_version, "get_version", _broken)
    result = await dev_tools.ha_dev_manage_mcp_server(action="info")

    assert result["data"]["installed_version"] is None
    assert result["data"]["version_mismatch"] is False
    [warning] = result["warnings"]
    assert "not compared" in warning


def test_probe_still_reads_when_the_cache_refresh_breaks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Python 3.14 with an editable homeassistant install (the official
    container image) raises KeyError from invalidate_caches (#1891)."""

    def _broken() -> None:
        raise KeyError("__editable__.homeassistant.finder.__path_hook__")

    monkeypatch.setattr(server_version.importlib, "invalidate_caches", _broken)
    monkeypatch.setattr(server_version, "get_version", lambda: "8.7.0.dev3077")

    assert server_version.detect_installed_version() == "8.7.0.dev3077"


def test_unreadable_metadata_is_no_installed_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """get_version's "unknown" is a failed read, not a version to restart into."""
    monkeypatch.setattr(server_version, "get_version", lambda: "unknown")

    assert server_version.detect_installed_version() is None


async def test_report_flags_a_reinstall_the_process_has_not_loaded(
    monkeypatch: pytest.MonkeyPatch, core_client: HomeAssistantClient
) -> None:
    monkeypatch.setattr(server_version, "__version__", "8.7.0")
    monkeypatch.setattr(server_version, "get_version", lambda: "8.7.0.dev3077")

    result = await BugReportTools(core_client).ha_report_issue()

    assert result["diagnostic_info"]["installed_version"] == "8.7.0.dev3077"
    assert result["diagnostic_info"]["version_mismatch"] is True
    assert "8.7.0.dev3077 is installed" in result["formatted_report"]
