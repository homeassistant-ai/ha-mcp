"""Search tool fixtures for overview reports."""

from __future__ import annotations

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools


@pytest.fixture
def smart(core_client: HomeAssistantClient) -> SmartSearchTools:
    return SmartSearchTools(client=core_client)


@pytest.fixture
def tools(core_client: HomeAssistantClient, smart: SmartSearchTools) -> SearchTools:
    return SearchTools(core_client, smart)


def _no_sidecar(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ha_mcp.stdio_settings_sidecar.live_sidecar_url", lambda: None)
