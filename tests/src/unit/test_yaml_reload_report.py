"""The repairs ha_config_set_yaml reports after a reload are Core's own rows.

``repair_issues`` are the rows of Core's ``repairs/list_issues`` raised by or
about the integrations the edit touches, with every field Core sends.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp import backup_manager as bm
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantConnectionError
from ha_mcp.config import Settings
from ha_mcp.tools.tools_yaml_config import YamlConfigTools

from ._backup_core import backup_settings as backup_settings
from ._backup_core import manage_backup
from ._config_dir_yaml import write_config_files
from ._core_setup import set_up_tools_entry

LEGACY_TEMPLATE = (
    "- platform: template\n  sensors:\n    legacy:\n      value_template: 'ok'\n"
)
CORE_REPAIR = "platform_integration_no_support_sensor_template"


@pytest.fixture
async def manager(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    backup_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> bm.BackupManager:
    """The backup manager on a ``hass`` with the File & YAML Tools entry, the
    integrations a template sensor reload needs, and writes without a preview."""
    for domain in ("config", "homeassistant", "system_log", "sensor", "template"):
        assert await async_setup_component(hass, domain, {})
    await set_up_tools_entry(hass)
    await write_config_files(hass, {"configuration.yaml": ""})
    monkeypatch.setattr(backup_settings, "enable_yaml_edit_confirm", False)
    return bm.get_backup_manager(component_core_client, backup_settings)


def _issue(hass: HomeAssistant, domain: str, issue_id: str, **kwargs: Any) -> None:
    ir.async_create_issue(
        hass,
        domain,
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=issue_id,
        **kwargs,
    )


async def test_the_reload_report_is_cores_rows(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
) -> None:
    """The legacy template sensor reloads with Core's repair: it comes back as
    ``repairs/list_issues`` sends it, an ignored repair with ``ignored``, and
    none Core hides for a disabled config entry."""
    assert await async_setup_component(hass, "repairs", {})
    _issue(hass, "template", "ignored")
    ir.async_ignore_issue(hass, "template", "ignored", True)
    disabled = MockConfigEntry(domain="template", disabled_by=ConfigEntryDisabler.USER)
    disabled.add_to_hass(hass)
    _issue(hass, "template", "of_a_disabled_entry", config_entry_id=disabled.entry_id)
    _issue(hass, "time_date", "unrelated")

    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="add", content=LEGACY_TEMPLATE
    )

    assert result["reload_service"] == "template.reload"
    assert "repair_domains" not in result
    reply = await component_core_client.send_websocket_message(
        {"type": "repairs/list_issues"}
    )
    assert reply["success"] is True, reply
    listed = reply["result"]["issues"]
    assert result["repair_issues"] == [
        row
        for row in listed
        if {row["domain"], row["issue_domain"]} & {"sensor", "template"}
    ]
    assert {row["issue_id"] for row in result["repair_issues"]} == {
        CORE_REPAIR,
        "ignored",
    }


@pytest.mark.parametrize("lost", [False, True], ids=["refused", "connection lost"])
async def test_unreadable_repairs_leave_the_applied_write_with_a_warning(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
    lost: bool,
) -> None:
    """Without Core's repairs integration ``repairs/list_issues`` is refused,
    and a lost connection answers nothing: either way the applied write still
    reports success and says why it has no repairs."""
    if lost:  # the write goes over REST, the repairs read over the WebSocket
        assert await async_setup_component(hass, "repairs", {})
        component_core_client.send_websocket_message = AsyncMock(  # type: ignore[method-assign]
            side_effect=HomeAssistantConnectionError("connection lost")
        )
    result = await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="add", content=LEGACY_TEMPLATE
    )

    assert result["written"] is True
    assert "repair_issues" not in result
    assert "repair_domains" not in result
    assert any("repair" in warning for warning in result["warnings"]), result


async def test_a_restore_reports_cores_repairs(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    manager: bm.BackupManager,
) -> None:
    """A restore of a YAML backup replays the key through the same reload."""
    assert await async_setup_component(hass, "repairs", {})
    await write_config_files(
        hass, {"configuration.yaml": "sensor:\n" + LEGACY_TEMPLATE}
    )
    await YamlConfigTools(component_core_client).ha_config_set_yaml(
        yaml_path="sensor", action="replace", content="[]\n"
    )
    [taken] = [s for s in manager.list_snapshots() if s["domain"] == "yaml"]

    result = await manage_backup(
        component_core_client,
        scope="edits",
        action="restore",
        backup_name=taken["name"],
    )

    restored = result["data"]["result"]
    assert "repair_domains" not in restored
    assert CORE_REPAIR in [row["issue_id"] for row in restored["repair_issues"]]
