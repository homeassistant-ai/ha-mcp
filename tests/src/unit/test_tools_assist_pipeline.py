"""ha_manage_pipeline sends Assist's integration commands and services to Core.

The tool runs on the server's own client connected to a real ``hass`` with
Core's Assist integrations: every listing, pipeline, conversation answer,
timer and refusal the tool returns is Core's own. Pipeline runs are in
test_tools_assist_pipeline_run.py.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest
from homeassistant.components.cloud.const import DATA_CLOUD
from homeassistant.components.timer_list.in_memory import InMemoryTimerListEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import intent
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import setup_test_component_platform

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools
from ha_mcp.utils.usage_logger import get_recent_logs

from ._assist_pipeline_core import RecordingAgent, partly_failed, stored_pipeline
from ._assist_pipeline_core import agent as agent
from ._assist_pipeline_core import agent_pipeline as agent_pipeline
from ._assist_pipeline_core import preferred as preferred
from ._assist_pipeline_core import tool as tool
from ._client_spies import sent_messages
from ._command_faults import pooled_socket, received, unanswered
from ._nabu_casa import log_in_to_nabu_casa
from ._tool_errors import rejected_call_body
from ._ws_transport import abort_transport, until


async def test_a_command_outside_assist_is_refused_before_core_is_asked(
    tool: AssistPipelineTools, core_client: HomeAssistantClient
) -> None:
    with sent_messages(core_client) as spy:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command="zwave_js/network_status")
        )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert "ha_manage_pipeline()" in body["error"]["suggestion"]
    spy.assert_not_awaited()


@pytest.mark.parametrize(
    ("arguments", "named"),
    [
        pytest.param(
            {"data": {"pipeline_id": "x"}, "listen": 5, "timeout": 60},
            ("data", "listen", "timeout"),
            id="no-command",
        ),
        pytest.param(
            {"command": "timer_list.create_timer", "listen": 5},
            ("listen",),
            id="listen-on-a-service",
        ),
        pytest.param(
            {
                "command": "assist_pipeline/pipeline/delete",
                "data": {"pipeline_id": "<redacted>", "id": 7},
            },
            ("pipeline_id", "id, type"),
            id="delete-data-core-must-not-get",
        ),
        pytest.param(
            {"command": "tts/engine/list", "integration": "tts"},
            ("integration",),
            id="integration-with-a-command",
        ),
    ],
)
async def test_input_the_call_cannot_use_is_refused_before_anything_is_sent(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    arguments: dict[str, Any],
    named: tuple[str, ...],
) -> None:
    """A parameter without effect is named instead of ignored, and a delete
    does not read its pipeline with data it would then refuse."""
    with sent_messages(core_client) as spy:
        body = await rejected_call_body(tool.ha_manage_pipeline(**arguments))

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    for name in named:
        assert name in body["error"]["message"]
    spy.assert_not_awaited()


@pytest.mark.parametrize(
    ("command", "data"),
    [
        pytest.param("conversation.process", {"text": "hi", "id": 7}, id="service"),
        *(
            pytest.param(command, {**data, name: 1}, id=f"{command}-{name}")
            for command, data in (
                ("assist_pipeline/pipeline/get", {}),
                (
                    "assist_pipeline/run",
                    {
                        "start_stage": "intent",
                        "end_stage": "intent",
                        "input": {"text": "hi"},
                    },
                ),
            )
            for name in ("command_type", "listen", "wait_timeout")
        ),
    ],
)
async def test_a_field_only_core_can_judge_is_left_to_core(
    tool: AssistPipelineTools, preferred: str, command: str, data: dict[str, Any]
) -> None:
    """A service's data cannot replace the envelope, and a field named like an
    option of the client reaches Core instead of setting that option."""
    body = await rejected_call_body(tool.ha_manage_pipeline(command=command, data=data))

    assert body["ha_error_code"] == "invalid_format"


# --- listing -----------------------------------------------------------------


async def test_the_listing_of_one_integration_holds_only_its_schemas(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Each command comes with Core's request schema, each service with Core's
    description."""
    listing = await tool.ha_manage_pipeline(integration="conversation")

    assert set(listing["commands"]) == set(listing["services"]) == {"conversation"}
    commands = {row["command"]: row for row in listing["commands"]["conversation"]}
    assert "text" in commands["conversation/process"]["schema"]["properties"]
    assert "text" in listing["services"]["conversation"]["process"]["fields"]


async def test_the_whole_listing_names_commands_without_their_schemas(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Every integration's schemas at once filled the caller's context."""
    listing = await tool.ha_manage_pipeline()

    assert "assist_pipeline/run" in listing["commands"]["assist_pipeline"]
    assert "conversation/process" in listing["commands"]["conversation"]
    assert "process" in listing["services"]["conversation"]
    assert "schema" not in str(listing)
    assert "fields" not in str(listing)
    # What Core has not loaded is left out without a warning.
    assert "timer_list" not in listing["commands"]
    assert "timer_list" not in listing["services"]
    assert "warnings" not in listing


async def test_the_listing_without_the_component_still_holds_the_services(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """Only the component lists a domain's commands; Core lists its services."""
    listing = await tool.ha_manage_pipeline()

    assert listing["commands"] == {}
    assert "process" in listing["services"]["conversation"]
    # One reason for all of them, said once.
    (warning,) = listing["warnings"]
    assert "assist_pipeline" in warning and "cloud" in warning
    assert "No ha_mcp_tools component answered" in warning


async def test_the_listing_of_an_integration_core_has_not_loaded_says_so(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    listing = await tool.ha_manage_pipeline(integration="timer_list")

    (warning,) = listing["warnings"]
    assert "timer_list" in warning


async def test_an_integration_with_commands_but_no_services_is_loaded(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    listing = await tool.ha_manage_pipeline(integration="stt")

    assert listing["commands"]["stt"]
    assert listing["services"] == {}
    assert "warnings" not in listing


async def test_a_command_core_has_not_loaded_points_to_its_integration(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """The tool sends it; Core answers that it does not know it."""
    body = await rejected_call_body(tool.ha_manage_pipeline(command="wyoming/info"))

    assert body["ha_error_code"] == "unknown_command"
    assert "integration='wyoming'" in body["error"]["suggestion"]


# --- pipelines ---------------------------------------------------------------


async def test_a_read_returns_cores_answer_whole(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, preferred: str
) -> None:
    result = await tool.ha_manage_pipeline(command="assist_pipeline/pipeline/get")

    assert result["result"] == await stored_pipeline(core_client)
    assert result["ws_command"] == "assist_pipeline/pipeline/get"


async def test_cores_refusal_of_a_partial_update_reaches_the_caller(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """Core's update takes the whole pipeline; its schema refuses a part."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command="assist_pipeline/pipeline/update",
            data={"pipeline_id": preferred, "name": "Renamed"},
        )
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["ha_error_code"] == "invalid_format"
    # Without the component there is no listing to send the caller to.
    assert "No ha_mcp_tools component answered" in body["error"]["suggestion"]
    assert "ha_manage_pipeline(" not in body["error"]["suggestion"]


async def test_an_engine_core_does_not_know_points_to_the_engines(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Core names the engine it does not know, not where to find the others."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command="tts/engine/voices",
            data={"engine_id": "tts.nope", "language": "en"},
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "tts.nope" in body["error"]["message"]
    assert "tts/engine/list" in body["error"]["suggestion"]
    # The call takes no entity.
    assert "ha_search" not in str(body["error"])


async def test_without_an_administrator_the_pointer_does_not_blame_the_install(
    component_core_client: HomeAssistantClient,
    read_only_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """The component is installed and refuses this token's user."""
    body = await rejected_call_body(
        AssistPipelineTools(read_only_client).ha_manage_pipeline(
            command="tts/engine/voices",
            data={"engine_id": "tts.nope", "language": "en"},
        )
    )

    assert "tts.nope" in body["error"]["message"]
    assert "administrators only" in body["error"]["suggestion"]
    assert "Install" not in body["error"]["suggestion"]


@pytest.mark.parametrize(
    ("command", "data", "code", "status"),
    [
        pytest.param(
            "assist_pipeline/pipeline/list", {}, "TIMEOUT_OPERATION", None, id="read"
        ),
        pytest.param(
            "assist_pipeline/pipeline/set_preferred",
            {"pipeline_id": "any"},
            "SERVICE_CALL_FAILED",
            "applied_but_unverified",
            id="write",
        ),
    ],
)
async def test_an_unanswered_command_says_whether_it_may_have_changed_anything(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    preferred: str,
    command: str,
    data: dict[str, Any],
    code: str,
    status: str | None,
) -> None:
    """A read that got no answer changed nothing and is safe to retry; a write
    may have been applied."""
    async with unanswered(hass, command, monkeypatch):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(command=command, data=data)
        )

    assert body["error"]["code"] == code
    assert body.get("status") == status


async def test_a_delete_returns_the_pipeline_as_stored(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
) -> None:
    """Core cannot restore a deleted pipeline; what it held comes back."""
    stored = await stored_pipeline(core_client, agent_pipeline)

    result = await tool.ha_manage_pipeline(
        command="assist_pipeline/pipeline/delete",
        data={"pipeline_id": agent_pipeline},
    )

    assert result["deleted_pipeline"] == stored
    listed = await tool.ha_manage_pipeline(command="assist_pipeline/pipeline/list")
    assert agent_pipeline not in {p["id"] for p in listed["result"]["pipelines"]}


async def test_a_delete_core_refuses_does_not_read_as_deleted(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """Core keeps its preferred pipeline."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command="assist_pipeline/pipeline/delete", data={"pipeline_id": preferred}
        )
    )

    assert body["ha_error_code"] == "not_allowed"
    assert "deleted_pipeline" not in body
    assert body["pipeline_before_delete"]["id"] == preferred
    # Looking the pipeline up would not help here.
    assert "ha_manage_pipeline(" not in str(body["error"]["suggestions"])


async def test_a_delete_without_a_pipeline_is_refused_by_cores_schema(
    tool: AssistPipelineTools, preferred: str
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(command="assist_pipeline/pipeline/delete", data={})
    )

    assert body["ha_error_code"] == "invalid_format"


async def test_a_delete_of_a_pipeline_core_cannot_read_is_not_sent(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """The refusal names where the pipelines are, not the read that failed, a
    write or a subscription."""
    with sent_messages(component_core_client) as spy:
        body = await rejected_call_body(
            tool.ha_manage_pipeline(
                command="assist_pipeline/pipeline/delete",
                data={"pipeline_id": "gone"},
            )
        )

    assert body["ha_error_code"] == "not_found"
    assert "assist_pipeline/pipeline/list" in body["error"]["suggestion"]
    for useless in ("pipeline/get", "pipeline/delete", "subscribe"):
        assert useless not in body["error"]["suggestion"]
    sent = [awaited.args[0]["type"] for awaited in spy.await_args_list]
    assert sent == ["assist_pipeline/pipeline/get"]


# --- conversation ------------------------------------------------------------


def _failed_to_handle(response: intent.IntentResponse) -> None:
    response.async_set_error(
        intent.IntentResponseErrorCode.FAILED_TO_HANDLE, "Sorry, something went wrong"
    )


def _agent_error(response: intent.IntentResponse) -> None:
    raise HomeAssistantError("Rate limited")


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param(partly_failed, id="partly-failed"),
        pytest.param(_failed_to_handle, id="failed-to-handle"),
        pytest.param(_agent_error, id="agent-error"),
    ],
)
async def test_process_returns_cores_answer_and_warns_what_its_speech_hides(
    tool: AssistPipelineTools, agent: RecordingAgent, reply: Any
) -> None:
    """Core keeps response_type action_done when only some targets failed,
    and answers a failed intent or agent with speech alone."""
    agent.reply = reply

    result = await tool.ha_manage_pipeline(
        command="conversation/process",
        data={"text": "turn on the lights", "agent_id": agent.agent_id},
    )

    assert result["result"]["response"]["language"] == "en"
    assert agent.inputs[0].text == "turn on the lights"
    assert len(result["warnings"]) == 1


async def test_process_without_trouble_has_no_warnings(
    tool: AssistPipelineTools, agent: RecordingAgent
) -> None:
    result = await tool.ha_manage_pipeline(
        command="conversation/process",
        data={"text": "turn on the light", "agent_id": agent.agent_id},
    )

    assert result["result"]["response"]["data"]["success"][0]["id"] == "light.kitchen"
    assert "warnings" not in result


# --- timers ------------------------------------------------------------------


class _Kitchen(InMemoryTimerListEntity):
    _attr_unique_id = "kitchen"
    _attr_name = "Kitchen"


@pytest.fixture
async def timer_list(hass: HomeAssistant, core_client: HomeAssistantClient) -> str:
    """Core's timer lists, with one that keeps its timers in memory."""
    assert await async_setup_component(hass, "homeassistant", {})
    setup_test_component_platform(hass, "timer_list", [_Kitchen()])
    assert await async_setup_component(
        hass, "timer_list", {"timer_list": {"platform": "test"}}
    )
    await hass.async_block_till_done()
    return "timer_list.kitchen"


async def test_a_timer_service_and_the_list_command_reach_core(
    tool: AssistPipelineTools, timer_list: str
) -> None:
    await tool.ha_manage_pipeline(
        command="timer_list.create_timer",
        data={"entity_id": timer_list, "name": "Pasta", "duration": "00:05:00"},
    )

    listed = await tool.ha_manage_pipeline(
        command="timer_list/item/list", data={"entity_id": timer_list}
    )

    (timer,) = listed["result"]["timers"]
    assert timer["name"] == "Pasta"
    # A running timer would outlive the test.
    await tool.ha_manage_pipeline(
        command="timer_list.cancel_timer",
        data={"entity_id": timer_list, "timer_id": timer["timer_id"]},
    )


async def test_an_entity_core_does_not_know_points_to_the_search_first(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    timer_list: str,
) -> None:
    """No Assist command lists timer list entities; the search finds them."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command="timer_list/item/list", data={"entity_id": "timer_list.nope"}
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "ha_search" in body["error"]["suggestion"]
    # Nor does the refused command suggest itself.
    assert "timer_list/item/list" not in str(body["error"]["suggestions"])


async def test_a_timer_core_does_not_know_points_to_the_timers(
    tool: AssistPipelineTools,
    component_core_client: HomeAssistantClient,
    timer_list: str,
) -> None:
    """A refused service leads to the command of its own integration that lists
    the ids, not to the pipelines."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            command="timer_list.cancel_timer",
            data={"entity_id": timer_list, "timer_id": "nope"},
        )
    )

    assert body["ha_error_code"] == "service_validation_error"
    # The entity was found, so the search for entities comes last.
    own, search = body["error"]["suggestions"]
    assert "timer_list/item/list" in own and "ha_search" in search
    assert "assist_pipeline" not in str(body["error"])


async def test_a_subscription_is_collected_for_the_listen_window(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tool: AssistPipelineTools,
    timer_list: str,
) -> None:
    """A timer created while the tool listens arrives as an event."""
    socket = await pooled_socket(core_client)
    # A failure in the group cancels the call and waits for it.
    async with asyncio.TaskGroup() as group:
        with received(hass, "timer_list/item/subscribe") as seen:
            listening = group.create_task(
                tool.ha_manage_pipeline(
                    command="timer_list/item/subscribe",
                    data={"entity_id": timer_list},
                    listen=600,
                )
            )
            await until(lambda: bool(seen["timer_list/item/subscribe"]))
        # Core answers a ping after what it sent before: the subscription's
        # answer here, the timer's event below.
        await socket.send_command("ping")
        await hass.services.async_call(
            "timer_list",
            "create_timer",
            {"entity_id": timer_list, "name": "Pasta", "duration": "00:05:00"},
            blocking=True,
        )
        await socket.send_command("ping")
        assert not listening.done()
        # Ends the window without waiting it out.
        abort_transport(socket)
    result = listening.result()

    changes = [e for e in result["events"] if e.get("type") == "change"]
    assert changes[0]["timer"]["name"] == "Pasta"
    await hass.services.async_call(
        "timer_list",
        "cancel_timer",
        {"entity_id": timer_list, "timer_id": changes[0]["timer"]["timer_id"]},
        blocking=True,
    )


# --- cloud -------------------------------------------------------------------


async def test_the_google_pin_reaches_core_but_no_log(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    tool: AssistPipelineTools,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Bug reports attach the usage log and the debug log."""
    await log_in_to_nabu_casa(hass, hass_storage, "https://example.ui.nabu.casa")
    caplog.set_level(logging.DEBUG, logger="ha_mcp")

    await tool.ha_manage_pipeline(
        command="cloud/update_prefs", data={"google_secure_devices_pin": "8642975"}
    )

    call = get_recent_logs(1)[0]
    prefs = hass.data[DATA_CLOUD].client.prefs
    assert prefs.google_secure_devices_pin == "8642975"
    assert call["parameters"]["command"] == "cloud/update_prefs"
    assert "8642975" not in str(call)
    logged = [r.getMessage() for r in caplog.records if r.name.startswith("ha_mcp")]
    assert any("cloud/update_prefs" in line for line in logged)
    assert not [line for line in logged if "8642975" in line]


@pytest.mark.parametrize(
    ("command", "data", "shown", "refused"),
    [
        pytest.param(
            "cloud/update_prefs",
            {"google_secure_devices_pin": 8642975},
            "8642975",
            "google_secure_devices_pin",
            id="number",
        ),
        pytest.param(
            "cloud/update_prefs",
            {"pin": "8642975", "nope": "unmasked"},
            "8642975",
            "not a valid option at 'nope'",
            id="unknown-fields-one-line-each",
        ),
        pytest.param(
            "cloud/update_prefs",
            {"prefs": {"google_secure_devices_pin": "8642975"}},
            "8642975",
            "not a valid option at 'prefs'",
            id="inside-the-refused-value",
        ),
        pytest.param(
            "conversation/agent/homeassistant/debug",
            {"sentences": "unlock Anna's door " * 40, "language": "en"},
            "unlock Anna",
            "expected a list at 'sentences'",
            id="cut-by-core",
        ),
    ],
)
async def test_a_value_core_refuses_stays_out_of_the_logs(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    tool: AssistPipelineTools,
    preferred: str,
    command: str,
    data: dict[str, Any],
    shown: str,
    refused: str,
) -> None:
    """Core's refusal repeats the value, which the logs mask in the arguments.
    The agent gets it, and the logged error stays the JSON it was."""
    await log_in_to_nabu_casa(hass, hass_storage, "https://example.ui.nabu.casa")
    caplog.set_level(logging.DEBUG, logger="ha_mcp")

    body = await rejected_call_body(tool.ha_manage_pipeline(command=command, data=data))

    assert shown in body["error"]["message"]
    call = get_recent_logs(1)[0]
    assert refused in json.loads(call["error_message"])["error"]["message"]
    assert shown not in str(call)
    logged = [r.getMessage() for r in caplog.records if r.name.startswith("ha_mcp")]
    # The received frame and the client's own line about the refusal.
    assert len([line for line in logged if "Got <redacted>" in line]) == 2
    assert not [line for line in logged if shown in line]


async def test_a_refused_value_without_a_secret_is_logged(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """It is what a reader of the log needs to see the mistake."""
    await rejected_call_body(
        tool.ha_manage_pipeline(
            command="assist_pipeline/pipeline/get", data={"pipeline_id": 4711}
        )
    )

    assert "Got 4711" in get_recent_logs(1)[0]["error_message"]
