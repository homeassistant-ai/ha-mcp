"""``ha_config_set_automation(run_sequence=...)``: the automation editor's Run
on one action, on real Home Assistant Core.

Core's ``execute_script`` runs the actions; how the tool reports Core's
answer is shared with the script tools and tested in ``test_script_run.py``.
Here: that the automation tool sends them, with their variables, and refuses
variables without a run, or a run mixed with a write or a runtime change.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_capture_events

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.exceptions import HomeAssistantCommandTimeout
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.client.websocket_client import HomeAssistantWebSocketClient

from .._tool_errors import error_of
from .._tools_config_automations_core import require_vendored_skills
from ._automation_enabled_core import (
    CONFIG_ID,
    ENTITY_ID,
    RAN,
    morning,
    morning_tools,
    set_automation,
    state_of,
)

_STEP = [{"event": "step_ran", "event_data": {"level": "{{ trigger.to_state.state }}"}}]
_TRIGGER = {"trigger": {"to_state": {"state": "on"}}}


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
        variables=_TRIGGER,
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

    result = await tools.ha_config_set_automation(
        run_sequence=_STEP, variables=_TRIGGER
    )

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
        pytest.param(
            {"run_sequence": _STEP, "force_replace": True},
            "force_replace",
            id="force_replace",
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


@pytest.mark.parametrize(
    ("call", "named"),
    [
        pytest.param({"entity_id": ENTITY_ID}, ["entity_id"], id="entity_id"),
        pytest.param({"entity_id": ""}, ["entity_id"], id="blank-entity_id"),
        pytest.param({"config_hash": "abc"}, ["config_hash"], id="config_hash"),
        pytest.param({"wait": False}, ["wait=False"], id="wait"),
        pytest.param(
            {"entity_id": ENTITY_ID, "config_hash": "abc", "wait": False},
            ["entity_id", "config_hash", "wait=False"],
            id="all",
        ),
    ],
)
async def test_run_sequence_runs_and_names_the_arguments_it_ignores(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
    call: dict[str, Any],
    named: list[str],
) -> None:
    """An automation's entity_id, config_hash or wait does not change the run:
    it runs, and the reply says what was ignored, so an agent that expected the
    automation's variables learns that they did not apply."""
    tools = await morning_tools(hass, core_client, monkeypatch)
    steps = async_capture_events(hass, "step_ran")

    result = await set_automation(
        tools,
        run_sequence=_STEP,
        variables=_TRIGGER,
        **call,
    )
    await hass.async_block_till_done()

    assert result["action"] == "run_sequence"
    assert [event.data for event in steps] == [{"level": "on"}]
    (warning,) = result["warnings"]
    assert warning.startswith(f"run_sequence ignored {', '.join(named)}:")


async def test_run_sequence_without_an_answer_keeps_both_warnings(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run Core did not answer keeps its may-still-run warning next to the
    one naming the ignored argument."""
    tools = await morning_tools(hass, core_client, monkeypatch)

    with patch.object(
        HomeAssistantWebSocketClient,
        "send_command",
        AsyncMock(side_effect=HomeAssistantCommandTimeout("Command timeout")),
    ):
        result = await set_automation(tools, run_sequence=_STEP, config_hash="abc")

    assert result["partial"] is True
    may_still_run, ignored = result["warnings"]
    assert "before sending them again" in may_still_run
    assert ignored.startswith("run_sequence ignored config_hash:")


async def test_run_sequence_without_ignored_arguments_has_no_warning(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tools = await morning_tools(hass, core_client, monkeypatch)

    result = await set_automation(
        tools,
        run_sequence=_STEP,
        variables=_TRIGGER,
    )

    assert result["action"] == "run_sequence"
    assert "warnings" not in result
