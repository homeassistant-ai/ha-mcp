"""Manual Local stdio diagnostics."""

from __future__ import annotations

from tests.src.unit._settings_ui_app import settings_http
from tests.src.unit._settings_ui_app import settings_world as settings_world


class TestStdioSection:
    async def _is_stdio(self) -> bool:
        async with settings_http() as http:
            response = await http.get("/api/settings/advanced")
        result: bool = response.json()["is_stdio"]
        return result

    async def test_the_sidecar_is_stdio(self) -> None:
        assert await self._is_stdio() is True
