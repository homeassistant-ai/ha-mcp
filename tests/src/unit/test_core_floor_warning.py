"""A server that meets a Home Assistant older than this release needs says so.

The component and the app refuse such a Home Assistant; a Docker, pip or stdio
server runs on it, so the agent is told in ``ha_get_overview`` and
``ha_get_system_health``. ``core_config.__version__`` is what Core's
``/api/config`` reports, so a test sets it to the release before the minimum's.
"""

import re
from pathlib import Path

import pytest
from homeassistant import core_config
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.core_floor import MIN_HOME_ASSISTANT_VERSION
from ha_mcp.tools.tools_system import SystemTools

from ._search_tool import search_tools_on

_OLD = "2026.12.4"


def _floor_warnings(result: dict[str, object]) -> list[str]:
    warnings = result.get("warnings") or []
    assert isinstance(warnings, list)
    # A release, also when the minimum is a beta the stable channel lacks.
    advice = re.compile(r"Update Home Assistant to [\d.]+ or newer")
    return [w for w in warnings if advice.search(w)]


@pytest.mark.parametrize("version", [_OLD, MIN_HOME_ASSISTANT_VERSION, None])
async def test_overview_warns_on_a_home_assistant_below_the_minimum(
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    version: str | None,
) -> None:
    """None keeps the Core under test, which meets the minimum."""
    if version:
        monkeypatch.setattr(core_config, "__version__", version)

    overview = await search_tools_on(
        core_client, tmp_path, monkeypatch
    ).ha_get_overview()

    assert bool(_floor_warnings(overview)) is (version == _OLD)


async def test_system_health_warns_on_a_home_assistant_below_the_minimum(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(core_config, "__version__", _OLD)
    assert await async_setup_component(hass, "system_health", {})
    frontend = {"frontend": {"development_repo": str(tmp_path)}}
    assert await async_setup_component(hass, "frontend", frontend)

    result = await SystemTools(core_client).ha_get_system_health()

    assert _floor_warnings(result)
