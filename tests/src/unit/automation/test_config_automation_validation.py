"""The input guards ha_config_set_automation applies itself.

Core validates the automation (required keys, root forms, trigger and
condition keys); these are HA-MCP's own checks, which reject before anything is
written: the scene.create misroute, the duplicate-id guard and the JSON parse error. A config
they let through is written to Core.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.ha_mcp_tools import websocket_api
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_config_automations import AutomationConfigTools

from .._config_writes import automation_tools
from .._tool_errors import error_of

_TRIGGER = {"trigger": "state", "entity_id": "input_boolean.guest_mode", "to": "on"}


@pytest.fixture
async def tools(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AutomationConfigTools:
    return await automation_tools(hass, core_client, monkeypatch)


async def _rejected(
    tools: AutomationConfigTools, config: Any, **kwargs: Any
) -> pytest.ExceptionInfo[ToolError]:
    with pytest.raises(ToolError) as exc_info:
        await tools.ha_config_set_automation(
            config=config, MandatoryBPS=False, **kwargs
        )
    return exc_info


async def _written(
    tools: AutomationConfigTools, core_client: HomeAssistantClient, config: dict
) -> dict[str, Any]:
    """Create the automation and return what Core stored for it."""
    result = await tools.ha_config_set_automation(config=config, MandatoryBPS=False)
    assert result["success"] is True, result
    stored: dict[str, Any] = await core_client.get_automation_config(
        result["entity_id"]
    )
    return stored


async def test_invalid_json_string_suggests_dict(tools: AutomationConfigTools) -> None:
    """A config sent as broken JSON text suggests passing it as a dict."""
    exc_info = await _rejected(tools, '{alias: "x", "triggers": []}')

    error = error_of(exc_info)
    assert error["code"] == "VALIDATION_INVALID_JSON"
    assert "dict" in json.dumps(error)


async def test_config_core_accepts_is_written_without_an_alias(
    tools: AutomationConfigTools, core_client: HomeAssistantClient
) -> None:
    """Core names an automation without an alias itself; refusing it here rejected a config Home Assistant accepts."""
    stored = await _written(tools, core_client, {"triggers": [_TRIGGER], "actions": []})

    assert stored["triggers"] == [_TRIGGER]


@pytest.mark.parametrize("with_component", [False, True])
@pytest.mark.parametrize(
    "config",
    [{"alias": "x"}, {"alias": "x", "triggers": []}, {"alias": "x", "icon": "mdi:bed"}],
    ids=["bare", "triggers", "another-script-key-first"],
)
async def test_a_script_as_automation_gets_cores_refusal_and_a_hint(
    hass: HomeAssistant,
    tools: AutomationConfigTools,
    config: dict[str, Any],
    with_component: bool,
) -> None:
    """Core refuses the 'sequence' key itself; the hint names the script tool."""
    if with_component:
        websocket_api.async_register_commands(hass)

    exc_info = await _rejected(
        tools, {**config, "sequence": [{"action": "light.turn_off"}]}
    )

    error = error_of(exc_info)
    assert error["code"] == "VALIDATION_FAILED"
    assert "ha_config_set_script" in error["suggestion"]


@pytest.mark.parametrize("actions_key", ["actions", "action"])
async def test_sequence_beside_actions_is_left_to_core(
    tools: AutomationConfigTools, core_client: HomeAssistantClient, actions_key: str
) -> None:
    """With actions present the config is not script-shaped; Core judges the stray 'sequence' key."""
    with pytest.raises(ToolError) as exc_info:
        await tools.ha_config_set_automation(
            config={
                "triggers": [_TRIGGER],
                "sequence": [],
                actions_key: [{"action": "light.turn_off"}],
            },
            MandatoryBPS=False,
        )

    error = error_of(exc_info)
    assert "ha_config_set_script" not in json.dumps(error)
    assert "sequence" in error["message"]


async def test_a_transform_that_makes_a_script_gets_the_same_hint(
    tools: AutomationConfigTools, core_client: HomeAssistantClient
) -> None:
    """Core's refusal of a transform's result carries the script hint too."""
    created = await tools.ha_config_set_automation(
        config={"alias": "Night", "triggers": [_TRIGGER], "actions": []},
        MandatoryBPS=False,
    )
    current = await tools.ha_config_get_automation(entity_id=created["entity_id"])

    with pytest.raises(ToolError) as exc_info:
        await tools.ha_config_set_automation(
            entity_id=created["entity_id"],
            config_hash=current["config_hash"],
            python_transform=(
                "del config['actions']; "
                "config['sequence'] = [{'action': 'light.turn_off'}]"
            ),
            MandatoryBPS=False,
        )

    error = error_of(exc_info)
    assert "at 'sequence'" in error["message"]
    assert "ha_config_set_script" in error["suggestion"]


async def test_enabled_in_config_alone_is_refused_by_core(
    tools: AutomationConfigTools,
) -> None:
    """The key is a tool parameter, not config; Core refuses it itself."""
    exc_info = await _rejected(
        tools, {"alias": "x", "triggers": [], "actions": [], "enabled": True}
    )

    error = error_of(exc_info)
    assert error["code"] == "VALIDATION_FAILED"
    assert "'enabled'" in error["message"]
    assert "pass enabled=True or False" in error["suggestion"]


async def test_a_script_with_a_misplaced_enabled_gets_both_hints_at_once(
    tools: AutomationConfigTools,
) -> None:
    exc_info = await _rejected(
        tools, {"sequence": [{"action": "light.turn_on"}], "enabled": True}
    )

    hints = " ".join(error_of(exc_info)["suggestions"])
    assert "ha_config_set_script" in hints
    assert "pass enabled=True or False" in hints


async def test_config_id_without_entity_id_is_refused_as_a_duplicate(
    tools: AutomationConfigTools,
) -> None:
    """Creating with another automation's id would write a second one."""
    exc_info = await _rejected(
        tools, {"id": "1700000000000", "triggers": [], "actions": []}
    )

    assert "entity_id='1700000000000'" in json.dumps(error_of(exc_info))


@pytest.mark.parametrize(
    "replaces",
    [("config_hash",), ("force_replace",), ("config_hash", "force_replace")],
    ids=["hash", "force", "both"],
)
async def test_a_replacement_without_entity_id_creates_no_second_automation(
    hass: HomeAssistant,
    tools: AutomationConfigTools,
    core_client: HomeAssistantClient,
    replaces: tuple[str, ...],
) -> None:
    """The caller read the automation and edits it, but forgot its entity_id:
    both would run from then on."""
    config = {"alias": "Morning", "triggers": [], "actions": []}
    created = await tools.ha_config_set_automation(config=config, MandatoryBPS=False)
    values = {"config_hash": created["config_hash"], "force_replace": True}
    edit = {
        "config": {**config, "description": "edited"},
        **{name: values[name] for name in replaces},
    }

    error = error_of(await _rejected(tools, **edit))

    given = " and ".join(replaces)
    assert error["message"].startswith(f"{given} given without an entity_id")
    assert f"leave out {given}" in json.dumps(error)
    assert hass.states.async_entity_ids("automation") == [created["entity_id"]]

    await tools.ha_config_set_automation(
        entity_id=created["entity_id"], MandatoryBPS=False, **edit
    )

    assert hass.states.async_entity_ids("automation") == [created["entity_id"]]
    stored = await core_client.get_automation_config(created["entity_id"])
    assert stored["description"] == "edited"


@pytest.mark.parametrize("with_component", [False, True])
async def test_an_empty_hash_does_not_block_a_create(
    hass: HomeAssistant, tools: AutomationConfigTools, with_component: bool
) -> None:
    """It counts as not given; Core 2027.1's editor, which the component serves,
    would refuse it as the hash of a changed automation."""
    if with_component:
        websocket_api.async_register_commands(hass)

    result = await tools.ha_config_set_automation(
        config={"triggers": [], "actions": []}, config_hash="", MandatoryBPS=False
    )

    assert result["operation"] == "created"


@pytest.mark.parametrize(
    "action",
    [
        {"action": "light.turn_on", "target": {"entity_id": "light.x"}},
        {"action": "scene.create", "data": {"scene_id": "movie_night"}},
    ],
    ids=["ordinary", "scene snapshot"],
)
async def test_an_automation_without_a_trigger_is_written(
    tools: AutomationConfigTools,
    core_client: HomeAssistantClient,
    action: dict[str, Any],
) -> None:
    """Core takes it, and ``automation.trigger`` runs it; a scene snapshot in
    one was refused as an automation that can never fire."""
    stored = await _written(
        tools, core_client, {"alias": "Draft", "triggers": [], "actions": [action]}
    )

    assert stored["actions"] == [action]


async def test_triggered_scene_snapshot_is_written(
    tools: AutomationConfigTools, core_client: HomeAssistantClient
) -> None:
    """A scene snapshot taken when a trigger fires is a real use and is saved."""
    stored = await _written(
        tools,
        core_client,
        {
            "alias": "Snapshot on guest mode",
            "triggers": [_TRIGGER],
            "actions": [
                {"action": "scene.create", "data": {"scene_id": "before_guests"}}
            ],
        },
    )

    assert stored["actions"][0]["action"] == "scene.create"


async def test_use_blueprint_empty_lists_are_stripped(
    hass: HomeAssistant,
    tools: AutomationConfigTools,
    core_client: HomeAssistantClient,
) -> None:
    """Core merges a blueprint instance's keys over the rendered blueprint, so an
    empty list sent with ``use_blueprint`` would erase the blueprint's own
    triggers or actions. Either root form is stripped before the write."""
    await hass.async_block_till_done()  # Core copies its own blueprints in.

    stored = await _written(
        tools,
        core_client,
        {
            "alias": "Motion Light",
            "use_blueprint": {
                "path": "homeassistant/motion_light.yaml",
                "input": {
                    "motion_entity": "binary_sensor.motion",
                    "light_target": {"entity_id": "light.kitchen"},
                },
            },
            "triggers": [],
            "action": [],
        },
    )

    assert "use_blueprint" in stored
    assert "triggers" not in stored
    assert "action" not in stored


async def test_an_empty_list_id_beside_a_blueprint_is_still_an_id(
    tools: AutomationConfigTools,
) -> None:
    """Dropping the empty lists dropped it too, and a new automation was made."""
    with pytest.raises(ToolError, match="Config contains 'id' field"):
        await tools.ha_config_set_automation(
            config={
                "id": [],
                "alias": "Motion Light",
                "use_blueprint": {"path": "homeassistant/motion_light.yaml"},
                "triggers": [],
            },
            MandatoryBPS=False,
        )


async def test_core_judges_an_empty_list_beside_a_blueprint_before_it_is_dropped(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``alias: []`` was dropped unseen, and the automation saved without a name."""
    tools = await automation_tools(hass, component_core_client, monkeypatch)
    await hass.async_block_till_done()  # Core copies its own blueprints in.
    config = {
        "alias": "Motion Light",
        "use_blueprint": {
            "path": "homeassistant/motion_light.yaml",
            "input": {
                "motion_entity": "binary_sensor.motion",
                "light_target": {"entity_id": "light.kitchen"},
            },
        },
        "triggers": [],
        "conditions": [],
        "actions": [],
    }

    refused = error_of(await _rejected(tools, {**config, "alias": []}))
    stored = await _written(tools, component_core_client, config)

    assert "alias" in refused["message"]
    assert set(stored) == {"id", "alias", "use_blueprint"}
