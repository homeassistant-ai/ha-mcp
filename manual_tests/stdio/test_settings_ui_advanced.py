"""Manual Local stdio diagnostics."""

from __future__ import annotations

from ha_mcp.config import (
    get_global_settings,
    reset_global_settings,
)
from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit.test_settings_ui_advanced import ADVANCED as ADVANCED
from tests.src.unit.test_settings_ui_advanced import (
    _no_advanced_variables as _no_advanced_variables,
)
from tests.src.unit.test_settings_ui_advanced import _save as _save


class TestSave:
    async def test_the_sidecar_port_takes_off_or_a_port_above_1023(self) -> None:
        """0 turns the pinned port off although it is under the port range."""
        for port in (0, 8099):
            response = await _save({"sidecar_pin_port": port})
            assert response.status_code == 200
            reset_global_settings()
            assert get_global_settings().sidecar_pin_port == port

        assert (await _save({"sidecar_pin_port": 80})).status_code == 400
