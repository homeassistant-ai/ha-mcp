"""Manual Local stdio diagnostics."""

from __future__ import annotations

from tests.src.unit._settings_ui_app import settings_world as settings_world
from tests.src.unit.test_settings_ui_routes import _is_stdio


class TestStdioSection:
    async def test_the_sidecar_is_stdio(self) -> None:
        assert await _is_stdio() is True
