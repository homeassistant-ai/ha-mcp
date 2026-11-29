"""Manual Local stdio diagnostics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import reset_global_settings
from tests.src.unit._settings_ui_app import settings_http
from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit._tools_addons_core import supervisor as supervisor
from tests.src.unit._tools_addons_core import target_app as target_app
from tests.src.unit.test_settings_ui_transfer_routes import EXPORT as EXPORT
from tests.src.unit.test_settings_ui_transfer_routes import IMPORT as IMPORT
from tests.src.unit.test_settings_ui_transfer_routes import _write as _write


async def test_the_sidecar_moves_settings_without_a_live_server(
    settings_world: Path,
    monkeypatch: pytest.MonkeyPatch,
    core_client: HomeAssistantClient,
    hass_access_token: str,
) -> None:
    # The sidecar reaches Home Assistant with the URL and token it inherits.
    monkeypatch.setenv("HOMEASSISTANT_URL", core_client.base_url)
    monkeypatch.setenv("HOMEASSISTANT_TOKEN", hass_access_token)
    reset_global_settings()
    _write(settings_world, "feature_flags.json", {"redact_secrets": True})
    async with settings_http(None, is_sidecar=True) as http:
        exported = (await http.post(EXPORT, json={})).json()
        exported["server_settings"]["features"] = {"redact_secrets": False}
        response = await http.post(IMPORT, json=exported)

    assert response.json()["restart_required"] is True
    assert json.loads((settings_world / "feature_flags.json").read_text()) == {
        "redact_secrets": False
    }
