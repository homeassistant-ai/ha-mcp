"""Manual Local stdio diagnostics."""

from __future__ import annotations

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import reset_global_settings
from tests.src.unit._settings_ui_app import settings_http
from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit.test_settings_ui_fs_custom_paths import PATHS as PATHS
from tests.src.unit.test_settings_ui_fs_custom_paths import (
    file_tools_on as file_tools_on,
)
from tests.src.unit.test_settings_ui_fs_custom_paths import tools_entry as tools_entry


@pytest.mark.usefixtures("file_tools_on", "tools_entry")
class TestEntrySetUp:
    async def test_the_sidecar_asks_with_a_client_of_its_own_and_closes_it(
        self,
        core_client: HomeAssistantClient,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The stdio sidecar has no server: it builds a client from the URL and
        token it inherits, and must not leave it open."""
        monkeypatch.setenv("HOMEASSISTANT_URL", core_client.base_url)
        monkeypatch.setenv("HOMEASSISTANT_TOKEN", core_client.token)
        reset_global_settings()
        closed: list[HomeAssistantClient] = []
        close = HomeAssistantClient.close

        async def recording_close(client: HomeAssistantClient) -> None:
            closed.append(client)
            await close(client)

        monkeypatch.setattr(HomeAssistantClient, "close", recording_close)

        async with settings_http(is_sidecar=True) as http:
            response = await http.get(PATHS)

        assert response.json()["available"] is True
        assert len(closed) == 1
        assert closed[0] is not core_client
