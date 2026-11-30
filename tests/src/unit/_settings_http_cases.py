"""Requests and fixtures shared by settings HTTP tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from homeassistant.core import HomeAssistant

from ha_mcp.config import ADVANCED_SETTINGS_FIELDS, reset_global_settings
from ha_mcp.server import HomeAssistantSmartMCPServer

from ._file_services import make_file_service
from ._settings_ui_app import settings_http

ADVANCED = "/api/settings/advanced"
FEATURES = "/api/settings/features"
PATHS = "/api/settings/fs-custom-paths"
TOOLS = "/api/settings/tools"
EXPORT = "/api/settings/transfer/export"
IMPORT = "/api/settings/transfer/import"


async def _save(body: Any) -> httpx.Response:
    async with settings_http() as http:
        return await http.post(ADVANCED, json=body)


@pytest.fixture(autouse=True)
def _no_advanced_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    for _field, env_name, *_rest in ADVANCED_SETTINGS_FIELDS:
        monkeypatch.delenv(env_name, raising=False)
    reset_global_settings()


@pytest.fixture
def file_tools_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ENABLE_BETA_FEATURES", "true")
    monkeypatch.setenv("HAMCP_ENABLE_FILESYSTEM_TOOLS", "true")
    reset_global_settings()


@pytest.fixture
async def tools_entry(hass: HomeAssistant) -> None:
    await make_file_service(hass, allowed="pyscript")


async def _is_stdio() -> bool:
    async with settings_http() as http:
        response = await http.get("/api/settings/advanced")
    result: bool = response.json()["is_stdio"]
    return result


async def _tools(server: HomeAssistantSmartMCPServer | None = None) -> dict[str, Any]:
    async with settings_http(server) as http:
        response = await http.get(TOOLS)
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def _write(directory: Path, name: str, document: dict[str, Any]) -> None:
    (directory / name).write_text(json.dumps(document), encoding="utf-8")
