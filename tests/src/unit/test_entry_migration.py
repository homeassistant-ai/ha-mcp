"""The one-time migration that clears a saved server package override."""

from __future__ import annotations

import logging
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_mcp_tools import entry_migration
from custom_components.ha_mcp_tools.config_flow import HaMcpToolsConfigFlow
from custom_components.ha_mcp_tools.const import DOMAIN

NOTICE = "server_override_removed"


async def _migrate(
    hass: HomeAssistant, minor_version: int, options: dict[str, Any]
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        minor_version=minor_version,
        options=options,
        data={
            "last_pip_spec": "old",
            "reinstall_requested": True,
            "secret_path": "/preserved",
        },
    )
    entry.add_to_hass(hass)
    # Core finds the component's migration hook itself, as it does at setup.
    assert await entry.async_migrate(hass) is True
    return entry


async def test_an_entry_from_before_the_update_loses_its_override(
    hass: HomeAssistant,
) -> None:
    entry = await _migrate(
        hass, 1, {"pip_spec": "ha-mcp-dev==9.0.0.dev1", "server_port": 9583}
    )
    assert dict(entry.options) == {"server_port": 9583}
    assert entry.minor_version == HaMcpToolsConfigFlow.MINOR_VERSION


async def test_a_version_two_entry_loses_the_developer_override_and_install_state(
    hass: HomeAssistant,
) -> None:
    entry = await _migrate(hass, 2, {"pip_spec": "ha-mcp-dev==9.0.0.dev1"})
    assert not entry.options
    assert dict(entry.data) == {"secret_path": "/preserved"}
    assert entry.minor_version == HaMcpToolsConfigFlow.MINOR_VERSION


async def test_a_removed_override_is_reported_without_quoting_it(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry now runs the component's own server: its owner is told which
    version that is, and the override, which can hold credentials, appears in
    neither message."""
    # A dev build's server version differs from the component's.
    monkeypatch.setattr(entry_migration, "BUNDLED_SERVER_VERSION", "9.9.9.dev5")
    secret = "https://user:tok-abc@example.invalid/ha_mcp.whl"
    with caplog.at_level(logging.WARNING):
        await _migrate(hass, 2, {"pip_spec": secret})

    issue = ir.async_get(hass).async_get_issue(DOMAIN, NOTICE)
    assert issue is not None
    assert issue.translation_placeholders == {"version": "9.9.9.dev5"}
    # It must outlast the restart that follows an update, and be dismissible.
    assert issue.is_persistent and not issue.is_fixable
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert any("override" in message for message in warnings)
    assert "tok-abc" not in caplog.text


@pytest.mark.parametrize("options", [{}, {"pip_spec": ""}, {"pip_spec": "  "}])
async def test_an_entry_without_an_override_gets_no_notice(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, options: dict[str, Any]
) -> None:
    with caplog.at_level(logging.WARNING):
        await _migrate(hass, 2, options)

    assert ir.async_get(hass).async_get_issue(DOMAIN, NOTICE) is None
    assert "override" not in caplog.text
