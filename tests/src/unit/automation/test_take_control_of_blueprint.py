"""``ha_config_set_automation(take_control_of_blueprint=True)`` on real Core (#2329).

Core renders the blueprint with the automation's own inputs, the installed
frontend's automation editor takes control of it, and the tool saves what the
editor holds. Core keeps the automation in ``automations.yaml`` and the
blueprint under ``blueprints/automation``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.components.config import view as config_view
from homeassistant.core import HomeAssistant
from homeassistant.util.yaml import dump

from custom_components.ha_mcp_tools.blueprint_take_control import take_control
from custom_components.ha_mcp_tools.frontend_build import FrontendBuild
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.backup_manager import get_backup_manager
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings, reset_global_settings
from ha_mcp.tools.tools_config_automations import AutomationConfigTools

from .._card_definitions_core import real_definitions
from .._config_dir_yaml import setup_from_configuration, write_config_files
from .._tool_errors import error_of

_ID = "automation.motion_light_kitchen"
_PATH = "b3/motion_light.yaml"
_INPUT = {"motion_entity": "binary_sensor.kitchen_motion", "light": "light.kitchen"}

_BLUEPRINT = """\
blueprint:
  name: Motion light
  domain: automation
  input:
    motion_entity:
      selector: {entity: {domain: binary_sensor}}
    light:
      selector: {entity: {domain: light}}
mode: restart
triggers:
  - trigger: state
    entity_id: !input motion_entity
    to: "on"
actions:
  - action: light.turn_on
    target:
      entity_id: !input light
"""

_BLUEPRINT_AUTOMATION: dict[str, Any] = {
    "id": "abc123unique",
    "alias": "Motion Light Kitchen",
    "description": "written by a human, must survive",
    "use_blueprint": {"path": _PATH, "input": _INPUT},
}


async def _automations(hass: HomeAssistant, *automations: dict[str, Any]) -> None:
    await write_config_files(
        hass,
        {
            f"blueprints/automation/{_PATH}": _BLUEPRINT,
            "automations.yaml": dump(list(automations)),
            "configuration.yaml": "automation: !include automations.yaml\n",
        },
    )
    await setup_from_configuration(hass, "automation")


@pytest.fixture
async def tools(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> AutomationConfigTools:
    """The automation tools over a blueprint automation."""
    await _automations(hass, _BLUEPRINT_AUTOMATION)
    return AutomationConfigTools(component_core_client)


async def _stored(client: HomeAssistantClient) -> dict[str, Any]:
    """The automation as Core's config API holds it now."""
    return await client.get_automation_config("abc123unique")


def _spy_upsert(client: HomeAssistantClient) -> Any:
    return patch.object(
        client, "upsert_automation_config", wraps=client.upsert_automation_config
    )


async def test_saves_cores_rendering_in_place_of_the_blueprint_link(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """What the automation does not set itself is the rendering's, including the
    blueprint's ``mode``; the stored config no longer references the blueprint."""
    rendered = await component_core_client.run_ws_command(
        {
            "type": "blueprint/substitute",
            "domain": "automation",
            "path": _PATH,
            "input": _INPUT,
        }
    )

    with _spy_upsert(component_core_client) as upsert:
        result = await tools.ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    assert result["success"] is True
    upsert.assert_awaited_once()
    stored = await _stored(component_core_client)
    assert "use_blueprint" not in stored
    assert stored["mode"] == "restart"
    expected = rendered["substituted_config"]
    assert {key: stored[key] for key in expected} == expected


async def test_identity_and_labels_survive_the_conversion(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """id/alias/description carry over, so the entity keeps its id and name."""
    await tools.ha_config_set_automation(
        entity_id=_ID, take_control_of_blueprint=True, wait=False
    )

    stored = await _stored(component_core_client)
    assert stored["id"] == "abc123unique"
    assert stored["alias"] == "Motion Light Kitchen"
    assert stored["description"] == "written by a human, must survive"


async def test_a_mode_the_automation_sets_itself_goes_as_in_the_ui(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """The editor keeps the rendering's ``mode``, not the automation's own."""
    await _automations(hass, {**_BLUEPRINT_AUTOMATION, "mode": "single"})

    await AutomationConfigTools(component_core_client).ha_config_set_automation(
        entity_id=_ID, take_control_of_blueprint=True, wait=False
    )

    assert (await _stored(component_core_client))["mode"] == "restart"


async def test_without_the_component_nothing_is_written(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Only the frontend, which the component runs, says what the automation
    keeps."""
    await _automations(hass, _BLUEPRINT_AUTOMATION)

    with _spy_upsert(core_client) as upsert, pytest.raises(ToolError) as exc:
        await AutomationConfigTools(core_client).ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    assert error_of(exc)["code"] == "COMPONENT_NOT_INSTALLED"
    upsert.assert_not_awaited()


async def test_a_frontend_without_the_editor_is_an_error_not_a_guess(
    tools: AutomationConfigTools,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(FrontendBuild, "module_at", lambda _build, _source: None)

    with (
        _spy_upsert(component_core_client) as upsert,
        pytest.raises(ToolError) as exc,
    ):
        await tools.ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    assert "ha-automation-editor.ts" in error_of(exc)["message"]
    upsert.assert_not_awaited()


def test_a_config_without_a_blueprint_has_no_take_control() -> None:
    """The editor's menu offers it for a blueprint config only."""
    with pytest.raises(ValueError, match="offers no Take control"):
        take_control(real_definitions(), "automation", {"alias": "x"}, {})


async def test_response_names_the_blueprint_it_detached_from(
    tools: AutomationConfigTools,
) -> None:
    result = await tools.ha_config_set_automation(
        entity_id=_ID, take_control_of_blueprint=True, wait=False
    )

    assert result["took_control_of_blueprint"] == _PATH


async def test_refuses_an_automation_that_uses_no_blueprint(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Nothing to take control of -- and nothing is written."""
    hand_written = {
        "id": "abc123unique",
        "alias": "Motion Light Kitchen",
        "triggers": [{"trigger": "event", "event_type": "kitchen_motion"}],
        "actions": [{"action": "light.turn_on"}],
    }
    await _automations(hass, hand_written)

    with _spy_upsert(component_core_client) as upsert, pytest.raises(ToolError) as exc:
        await AutomationConfigTools(component_core_client).ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    error = error_of(exc)
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "use_blueprint" in error["suggestions"][0]
    upsert.assert_not_awaited()


async def test_requires_an_entity_id(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """There is no automation to convert without one."""
    with _spy_upsert(component_core_client) as upsert, pytest.raises(ToolError) as exc:
        await tools.ha_config_set_automation(take_control_of_blueprint=True)

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    upsert.assert_not_awaited()


@pytest.mark.parametrize(
    "extra",
    [
        {"config": {"alias": "x", "triggers": [], "actions": []}},
        {"python_transform": "config['mode'] = 'single'", "config_hash": "h"},
    ],
    ids=["with_config", "with_python_transform"],
)
async def test_refuses_to_combine_with_another_write_mode(
    tools: AutomationConfigTools,
    component_core_client: HomeAssistantClient,
    extra: dict[str, Any],
) -> None:
    """Take control replaces the whole config, so pairing it is a caller mistake."""
    with _spy_upsert(component_core_client) as upsert, pytest.raises(ToolError) as exc:
        await tools.ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, **extra
        )

    assert error_of(exc)["code"] == "VALIDATION_INVALID_PARAMETER"
    upsert.assert_not_awaited()


async def test_a_missing_input_is_reported_as_a_validation_failure(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Core answers every substitute failure alike; its text names the missing input."""
    missing_light = {
        **_BLUEPRINT_AUTOMATION,
        "use_blueprint": {
            "path": _PATH,
            "input": {"motion_entity": "binary_sensor.kitchen_motion"},
        },
    }
    await _automations(hass, missing_light)

    with _spy_upsert(component_core_client) as upsert, pytest.raises(ToolError) as exc:
        await AutomationConfigTools(component_core_client).ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    assert error_of(exc)["code"] == "VALIDATION_FAILED"
    upsert.assert_not_awaited()


async def test_the_blueprint_version_is_what_gets_snapshotted(
    tools: AutomationConfigTools,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Take control is one-way, so the backup must hold the blueprint version.

    No ``config`` is passed on this path, so the snapshot target can only come
    from ``entity_id``.
    """
    monkeypatch.setenv("ENABLE_AUTO_BACKUP", "true")
    monkeypatch.setenv("HAMCP_BACKUP_DIR", str(tmp_path / "backups"))
    reset_global_settings()

    await tools.ha_config_set_automation(
        entity_id=_ID, take_control_of_blueprint=True, wait=False
    )

    manager = get_backup_manager(component_core_client, get_global_settings())
    [row] = manager.list_snapshots(domain="automation")
    snapshot = manager.read_snapshot(row["name"])
    assert snapshot["config"]["use_blueprint"] == _BLUEPRINT_AUTOMATION["use_blueprint"]


async def test_take_control_does_not_wait_on_the_blueprint_usage_index(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """No usage-index lookup is made, because the conversion need not clear it.

    Verified live against Home Assistant 2026.12: while the converted config
    runs exactly as the blueprint's did, the blueprint still counts the
    automation as a user, and a reload does not change that. A wait here would
    then always time out. The default ``wait=True`` is where it would live.
    """
    with patch.object(
        component_core_client,
        "run_ws_command",
        wraps=component_core_client.run_ws_command,
    ) as sent:
        result = await tools.ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True
        )

    assert result["success"] is True
    assert not [
        call
        for call in sent.await_args_list
        if call.args[0]["type"] == "search/related"
    ]


# --------------------------------------------- optimistic locking on its own read


async def test_a_concurrent_edit_between_read_and_write_is_caught(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """Take control locks the write against the config it actually read.

    It is a read-modify-write the TOOL performs, so the caller has no config
    to lock against and cannot supply a hash. Here another writer renames the
    automation in ``automations.yaml`` after the tool's first read; without the
    tool's own hash that edit would be silently overwritten.
    """
    load_yaml = config_view.load_yaml
    edited = {**_BLUEPRINT_AUTOMATION, "alias": "renamed by someone else"}
    reads: list[str] = []

    def read_after_another_writer(path: str) -> Any:
        if path.endswith("automations.yaml"):
            reads.append(path)
            if len(reads) == 2:
                Path(path).write_text(dump([edited]))
        return load_yaml(path)

    with (
        patch.object(config_view, "load_yaml", read_after_another_writer),
        _spy_upsert(component_core_client) as upsert,
        pytest.raises(ToolError) as exc,
    ):
        await tools.ha_config_set_automation(
            entity_id=_ID, take_control_of_blueprint=True, wait=False
        )

    assert "conflict" in error_of(exc)["message"]
    upsert.assert_not_awaited()
    assert (await _stored(component_core_client))["alias"] == "renamed by someone else"


async def test_an_explicit_caller_hash_still_wins(
    tools: AutomationConfigTools, component_core_client: HomeAssistantClient
) -> None:
    """A caller locking against a config THEY read keeps that guarantee."""
    with _spy_upsert(component_core_client) as upsert, pytest.raises(ToolError) as exc:
        await tools.ha_config_set_automation(
            entity_id=_ID,
            take_control_of_blueprint=True,
            config_hash="a-hash-that-does-not-match",
            wait=False,
        )

    assert "conflict" in error_of(exc)["message"]
    upsert.assert_not_awaited()
