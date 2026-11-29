"""Manual Local stdio diagnostics."""

from __future__ import annotations

import pytest

from tests.src.unit._settings_ui_app import (
    APP_TOKEN,
    settings_http,
)
from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit._tools_addons_core import supervisor as supervisor
from tests.src.unit._tools_addons_core import target_app as target_app
from tests.src.unit.test_settings_ui_app_options import FEATURES as FEATURES


class TestFeatureFlagSave:
    async def test_the_sidecar_with_an_inherited_token_cannot_save_to_supervisor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The stdio sidecar inherits its parent's environment but has no server."""
        monkeypatch.setenv("SUPERVISOR_TOKEN", APP_TOKEN)

        async with settings_http(is_sidecar=True) as http:
            response = await http.post(
                FEATURES, json={"flags": {"enable_tool_search": True}}
            )

        assert response.status_code == 500
        assert response.json()["error"]["code"] == "INTERNAL_ERROR"
