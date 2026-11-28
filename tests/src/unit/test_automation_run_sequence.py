"""``ha_config_set_automation(run_sequence=...)``: the automation editor's Run
on one action, on real Home Assistant Core.

Core's ``execute_script`` runs the actions; how the tool reports Core's
answer is shared with the script tools and tested in ``test_script_run.py``.
Here: that the automation tool sends them, with their variables, and refuses
variables without a run, or a run mixed with a write or a runtime change.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_capture_events

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient

from ._automation_enabled_core import (
    CONFIG_ID,
    ENTITY_ID,
    RAN,
    morning,
    morning_tools,
    set_automation,
    state_of,
)
from ._tool_errors import error_of
from ._tools_config_automations_core import require_vendored_skills

_STEP = [{"event": "step_ran", "event_data": {"level": "{{ trigger.to_state.state }}"}}]


async def test_run_sequence_runs_the_actions_without_touching_the_automation(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The step runs, as documented without an entity_id, with the trigger
    data passed as variables; the stored automation is neither changed nor
    run."""
    tools = await morning_tools(hass, core_client, monkeypatch)
    steps = async_capture_events(hass, "step_ran")
    runs = async_capture_events(hass, RAN)

    result = await set_automation(
        tools,
        run_sequence=_STEP,
        variables={"trigger": {"to_state": {"state": "on"}}},
    )
    await hass.async_block_till_done()

    assert result["action"] == "run_sequence"
    assert [event.data for event in steps] == [{"level": "on"}]
    assert runs == []
    assert state_of(hass) == "on"
    assert await core_client.get_automation_config(CONFIG_ID) == {
        "id": CONFIG_ID,
        **morning(),
    }


async def test_run_sequence_carries_the_skill_content_like_every_other_call(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    require_vendored_skills()
    tools = await morning_tools(hass, core_client, monkeypatch)

    result = await tools.ha_config_set_automation(run_sequence=_STEP)

    assert result["action"] == "run_sequence"
    assert result["skill_content"]


@pytest.mark.parametrize(
    ("call", "refusal"),
    [
        pytest.param(
            {"variables": {"level": 1}},
            "only apply with run_sequence",
            id="variables-alone",
        ),
        pytest.param(
            {"run_sequence": _STEP, "config": morning(2)}, "config", id="config"
        ),
        pytest.param(
            {"run_sequence": _STEP, "python_transform": "config['mode'] = 'single'"},
            "python_transform",
            id="python_transform",
        ),
        pytest.param(
            {"run_sequence": _STEP, "take_control_of_blueprint": True},
            "take_control_of_blueprint",
            id="take_control",
        ),
        pytest.param(
            {"run_sequence": _STEP, "category": "evening"}, "category", id="category"
        ),
        pytest.param(
            {"run_sequence": _STEP, "enabled": False}, "enabled", id="enabled"
        ),
        pytest.param(
            {"run_sequence": _STEP, "run_actions": True},
            "run_actions",
            id="run_actions",
        ),
    ],
)
async def test_run_sequence_refuses_variables_alone_or_another_mode(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    call: dict[str, Any],
    refusal: str,
) -> None:
    """Variables without a run do nothing, and a run mixed with a write or a
    runtime change would leave unclear what happened: both are refused before
    anything runs or is written."""
    tools = await morning_tools(hass, core_client, monkeypatch)
    steps = async_capture_events(hass, "step_ran")
    runs = async_capture_events(hass, RAN)

    with pytest.raises(ToolError) as exc_info:
        await set_automation(tools, entity_id=ENTITY_ID, **call)
    await hass.async_block_till_done()

    error = error_of(exc_info)
    assert error["code"] == "VALIDATION_INVALID_PARAMETER"
    assert refusal in error["message"]
    assert steps == runs == []
    assert state_of(hass) == "on"
    assert await core_client.get_automation_config(CONFIG_ID) == {
        "id": CONFIG_ID,
        **morning(),
    }
