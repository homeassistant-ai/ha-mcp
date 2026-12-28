"""The ha_config_set_yaml tool on a real Core, shared by its unit modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml
from homeassistant.core import HomeAssistant

from ha_mcp import config
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_yaml_config import YAML_PACKAGES_FLAG_BY_KEY, YamlConfigTools

from .._config_dir_yaml import write_config_files
from .._core_setup import set_up_tools_entry

CONFIGURATION = "homeassistant:\n  name: Home\n"
PACKAGES = "homeassistant:\n  packages: !include_dir_named packages\n"
# Core loads themes only from what ``frontend: themes:`` reads.
THEMES = "frontend:\n  themes: !include_dir_merge_named themes\n"


@pytest.fixture
async def tool(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    backup_settings: config.Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> YamlConfigTools:
    """The tool on a ``hass`` with the File & YAML Tools entry: one-call edits,
    every package key allowed, no extra write keys."""
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    monkeypatch.setattr(backup_settings, "extra_yaml_write_keys", "")
    for flag in YAML_PACKAGES_FLAG_BY_KEY.values():
        monkeypatch.setattr(backup_settings, flag, True)
    await write_config_files(hass, {"configuration.yaml": CONFIGURATION})
    await set_up_tools_entry(hass)
    return YamlConfigTools(core_client)


async def _read(hass: HomeAssistant, name: str) -> str:
    return await hass.async_add_executor_job(Path(hass.config.path(name)).read_text)


async def _loaded(hass: HomeAssistant, name: str) -> Any:
    return yaml.safe_load(await _read(hass, name))


async def _exists(hass: HomeAssistant, name: str) -> bool:
    return await hass.async_add_executor_job(Path(hass.config.path(name)).exists)
