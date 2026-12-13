"""What a call of ``ha_manage_pipeline`` leaves in the usage log.

``ha_report_issue`` publishes the log, and the tool's data holds what a user said.
"""

import json

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp import FastMCP
from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_assist_pipeline import (
    AssistPipelineTools,
    register_assist_pipeline_tools,
)
from ha_mcp.tools.validation_middleware import ValidationErrorMiddleware
from ha_mcp.utils.usage_logger import get_recent_logs, log_tool_call

from ._tool_errors import rejected_call_body


async def test_a_call_to_assist_is_logged_by_its_field_names(
    core_client: HomeAssistantClient,
) -> None:
    """What a user says, or a PIN, sits under names only Core knows;
    ha_report_issue would publish it."""
    await rejected_call_body(
        AssistPipelineTools(core_client).ha_manage_pipeline(
            command="assist_satellite.announce",
            data={"message": "Alex is at the front door"},
        )
    )

    logged = get_recent_logs(1)[0]
    assert logged["parameters"] == {
        "command": "assist_satellite.announce",
        "data": ["message"],
    }
    assert "front door" not in json.dumps(logged)


async def test_a_value_core_refuses_is_logged_by_its_error_codes(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Core's refusal repeats the value."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "assist_pipeline", {})
    body = await rejected_call_body(
        AssistPipelineTools(core_client).ha_manage_pipeline(
            command="assist_pipeline/run",
            data={"start_stage": "intent", "input": "unlock the front door"},
        )
    )

    assert "front door" in body["error"]["message"]
    logged = get_recent_logs(1)[0]
    assert "front door" not in json.dumps(logged)
    for code in (body["error"]["code"], "invalid_format"):
        assert code in logged["error_message"]


@pytest.mark.parametrize("error", ["4711", '{"n": 4711}'])
async def test_an_assist_error_of_another_form_is_masked(error: str) -> None:
    log_tool_call("ha_manage_pipeline", {}, 1.0, False, error)

    assert get_recent_logs(1)[0]["error_message"] == "[REDACTED]"


async def test_speech_beside_data_stays_out_of_the_log(
    core_client: HomeAssistantClient,
) -> None:
    """The call is refused for the argument, whose name the log keeps."""
    mcp = FastMCP("test")
    mcp.add_middleware(ValidationErrorMiddleware())
    register_assist_pipeline_tools(mcp, core_client)

    with pytest.raises(ToolError):
        await mcp.call_tool(
            "ha_manage_pipeline",
            {"command": "conversation/process", "text": "unlock the front door"},
        )

    logged = get_recent_logs(1)[0]
    assert logged["parameters"]["command"] == "conversation/process"
    assert "text" in logged["parameters"]
    assert "text" in logged["error_message"]
    assert "front door" not in json.dumps(logged)


async def test_a_call_without_command_and_data_is_logged(
    core_client: HomeAssistantClient,
) -> None:
    """An MCP client's call carries every argument left out as None; a crash
    in the masking would lose the entry without a trace."""
    await AssistPipelineTools(core_client).ha_manage_pipeline(command=None, data=None)

    logged = get_recent_logs(1)[0]
    assert logged["tool_name"] == "ha_manage_pipeline"
    assert logged["parameters"] == {"command": None, "data": None}
    assert logged["error_message"] is None
