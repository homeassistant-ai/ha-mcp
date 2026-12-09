"""ha_manage_pipeline reads and writes Assist pipelines in Core.

The tool runs on the server's own client connected to a real ``hass`` with
Core's ``assist_pipeline`` and ``conversation`` integrations: every pipeline,
list, option, refusal and run record the tool reads is Core's own. Sentences
run through a pipeline are in test_tools_assist_pipeline_process.py.
"""

from __future__ import annotations

from collections.abc import AsyncIterable, Awaitable, Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.components import conversation, tts, wake_word
from homeassistant.config_entries import ConfigEntry, ConfigFlow
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    MockModule,
    mock_config_flow,
    mock_integration,
    mock_platform,
    setup_test_component_platform,
)

from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantCommandNotSent,
)
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools

from ._assist_pipeline_core import RecordingAgent, core_result
from ._assist_pipeline_core import agent as agent
from ._assist_pipeline_core import agent_pipeline as agent_pipeline
from ._assist_pipeline_core import preferred as preferred
from ._assist_pipeline_core import tool as tool
from ._client_spies import sent_messages
from ._command_faults import (
    before_handling,
    dropped_on,
    pooled_socket,
    unanswered,
)
from ._tool_errors import rejected_call_body

Call = Callable[[AssistPipelineTools], Awaitable[Any]]


# --- what is refused before Home Assistant is asked ---------------------------


@pytest.mark.parametrize(
    ("call", "code", "names"),
    [
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="update", config={"name": "x"}),
            "VALIDATION_MISSING_PARAMETER",
            "pipeline_id",
            id="update-without-pipeline-id",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="delete"),
            "VALIDATION_MISSING_PARAMETER",
            "pipeline_id",
            id="delete-without-pipeline-id",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="set_preferred"),
            "VALIDATION_MISSING_PARAMETER",
            "pipeline_id",
            id="set-preferred-without-pipeline-id",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="runs"),
            "VALIDATION_MISSING_PARAMETER",
            "pipeline_id",
            id="runs-without-pipeline-id",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="update", pipeline_id="voice"),
            "VALIDATION_INVALID_PARAMETER",
            "No Assist pipeline changes requested",
            id="update-without-changes",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(
                action="update", pipeline_id="voice", config={"id": "voice"}
            ),
            "VALIDATION_INVALID_PARAMETER",
            "No Assist pipeline changes requested",
            id="update-with-only-the-pipeline-id-in-config",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(
                action="update",
                pipeline_id="voice",
                language="de",
                config={"name": "Voice"},
            ),
            "VALIDATION_INVALID_PARAMETER",
            "language in config",
            id="update-with-the-language-outside-config",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(
                action="create", config={"name": "x", "_wait_timeout": 1}
            ),
            "VALIDATION_FAILED",
            "reserved WebSocket transport fields",
            id="create-with-a-transport-key-in-config",
        ),
        pytest.param(
            lambda t: t.ha_manage_pipeline(action="options", engine_id="tts.piper"),
            "VALIDATION_MISSING_PARAMETER",
            "language",
            id="voices-without-a-language",
        ),
    ],
)
async def test_an_incomplete_pipeline_request_is_refused_before_core_is_asked(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    call: Call,
    code: str,
    names: str,
) -> None:
    """Each is answered before a round trip. Without the check Core would
    refuse a missing pipeline id only after a get (update, delete), a
    write attempt (set_preferred) or its own schema check (runs), an
    update without changes (or with only the pipeline's id, which is
    dropped) would rewrite the pipeline unchanged, language outside
    config would be ignored, a transport key in config would reach the
    client instead of Core and a voices list asked for without a
    language skipped."""
    with sent_messages(core_client) as spy:
        body = await rejected_call_body(call(tool))

    assert body["error"]["code"] == code
    assert names in body["error"]["message"]
    spy.assert_not_awaited()


# --- Home Assistant not answering ---------------------------------------------


async def test_list_reports_an_unreachable_home_assistant(
    hass: HomeAssistant, unreachable_client: HomeAssistantClient
) -> None:
    body = await rejected_call_body(
        AssistPipelineTools(unreachable_client).ha_manage_pipeline(action="list")
    )

    assert body["success"] is False
    assert body["error"]["code"] == "CONNECTION_FAILED"


# --- pipelines ------------------------------------------------------------------


async def test_get_without_an_id_reads_the_preferred_pipeline(
    tool: AssistPipelineTools, preferred: str
) -> None:
    result = await tool.ha_manage_pipeline(action="get")

    assert result["pipeline_id"] == preferred
    assert result["pipeline"]["id"] == preferred


async def test_list_reports_cores_pipelines_and_the_preferred_one(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
) -> None:
    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")

    result = await tool.ha_manage_pipeline(action="list")

    assert result["pipelines"] == listed["pipelines"]
    assert result["preferred_pipeline"] == listed["preferred_pipeline"]
    assert result["count"] == len(listed["pipelines"]) == 2


@pytest.mark.parametrize("action", ["get", "set_preferred"])
async def test_core_not_finding_the_pipeline_points_to_the_list(
    tool: AssistPipelineTools, preferred: str, action: str
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(action=action, pipeline_id="voice")
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert body["ha_error_code"] == "not_found"
    assert body["pipeline_id"] == "voice"
    assert "action='list'" in body["error"]["suggestion"]


async def test_create_clones_the_preferred_pipeline_under_the_config(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, preferred: str
) -> None:
    stored = await core_result(core_client, type="assist_pipeline/pipeline/get")

    result = await tool.ha_manage_pipeline(
        action="create", config={"name": "Kitchen", "tts_voice": "Ryan"}
    )

    created = await core_result(
        core_client,
        type="assist_pipeline/pipeline/get",
        pipeline_id=result["pipeline_id"],
    )
    assert result["pipeline"] == created
    assert created == {
        **stored,
        "id": result["pipeline_id"],
        "name": "Kitchen",
        "tts_voice": "Ryan",
    }
    assert result["preferred_changed"] is False


async def test_create_clones_the_base_pipeline_it_is_given(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, agent_pipeline: str
) -> None:
    base = await core_result(
        core_client, type="assist_pipeline/pipeline/get", pipeline_id=agent_pipeline
    )

    result = await tool.ha_manage_pipeline(
        action="create", base_pipeline_id=agent_pipeline, config={"name": "Copy"}
    )

    created = await core_result(
        core_client,
        type="assist_pipeline/pipeline/get",
        pipeline_id=result["pipeline_id"],
    )
    assert created == {**base, "id": result["pipeline_id"], "name": "Copy"}


async def test_a_read_pipeline_passed_as_config_is_created_under_a_new_id(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, agent_pipeline: str
) -> None:
    """What get and delete return carries the pipeline's id, which must not
    reach the WebSocket message as its id."""
    read = await tool.ha_manage_pipeline(action="get", pipeline_id=agent_pipeline)

    result = await tool.ha_manage_pipeline(
        action="create", config={**read["pipeline"], "name": "Again"}
    )

    assert result["pipeline_id"] != agent_pipeline
    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")
    assert {agent_pipeline, result["pipeline_id"]} <= {
        pipeline["id"] for pipeline in listed["pipelines"]
    }


async def test_update_changes_only_the_config_fields_and_null_clears_one(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent: RecordingAgent,
    agent_pipeline: str,
) -> None:
    """The pipeline is not the preferred one, so the fields kept are its own."""
    await tool.ha_manage_pipeline(
        action="update", pipeline_id=agent_pipeline, config={"tts_voice": "Ryan"}
    )
    read = {"type": "assist_pipeline/pipeline/get", "pipeline_id": agent_pipeline}
    before = await core_result(core_client, **read)

    result = await tool.ha_manage_pipeline(
        action="update",
        pipeline_id=agent_pipeline,
        config={"tts_voice": None, "prefer_local_intents": True},
    )

    after = await core_result(core_client, **read)
    assert after == {**before, "tts_voice": None, "prefer_local_intents": True}
    assert after["conversation_engine"] == agent.agent_id
    assert result["pipeline"] == after


async def test_core_refusing_a_field_reaches_the_caller_with_its_code(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, preferred: str
) -> None:
    """The tool holds no copy of the pipeline schema: Core judges the fields."""
    before = await core_result(core_client, type="assist_pipeline/pipeline/list")

    body = await rejected_call_body(
        tool.ha_manage_pipeline(action="create", config={"wake_word": "jarvis"})
    )

    assert body["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
    assert body["ha_error_code"] == "invalid_format"
    assert "wake_word" in body["error"]["message"]
    assert (
        await core_result(core_client, type="assist_pipeline/pipeline/list") == before
    )


@pytest.mark.parametrize(
    "request_",
    [
        {"action": "create", "config": {"name": "Copy"}, "make_preferred": True},
        {"action": "update", "make_preferred": True},
        {"action": "set_preferred"},
    ],
    ids=["create", "update", "set-preferred"],
)
async def test_the_pipeline_made_preferred_is_what_core_prefers(
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
    request_: dict[str, Any],
) -> None:
    """create prefers the pipeline it wrote, update and set_preferred the one
    they name; update needs no config for it and leaves the fields alone."""
    read = {"type": "assist_pipeline/pipeline/get", "pipeline_id": agent_pipeline}
    before = await core_result(core_client, **read)
    target = (
        {"base_pipeline_id": agent_pipeline}
        if request_["action"] == "create"
        else {"pipeline_id": agent_pipeline}
    )

    result = await tool.ha_manage_pipeline(**request_, **target)

    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")
    assert listed["preferred_pipeline"] == result["pipeline_id"]
    if request_["action"] == "create":
        assert result["pipeline_id"] != agent_pipeline
    else:
        assert result["pipeline_id"] == agent_pipeline
    assert await core_result(core_client, **read) == before
    if request_["action"] != "set_preferred":
        assert result["preferred_changed"] is True


async def assert_copy_kept(
    core_client: HomeAssistantClient, result: dict[str, Any], preferred: str
) -> None:
    """Core holds the new pipeline, still prefers the old one, and the call
    returned the new ID with a hint to retry."""
    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")
    copies = [p["id"] for p in listed["pipelines"] if p["name"] == "Copy"]
    assert copies == [result["pipeline_id"]]
    assert listed["preferred_pipeline"] == preferred
    assert "set_preferred" in result["warnings"][0]


async def test_create_keeps_the_new_pipeline_when_making_it_preferred_fails(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """The pipeline is written; the call reports its ID instead of failing, and
    preferred_changed null since the dropped answer leaves the change unknown."""
    with dropped_on(
        hass, "assist_pipeline/pipeline/set_preferred", await pooled_socket(core_client)
    ):
        result = await tool.ha_manage_pipeline(
            action="create", config={"name": "Copy"}, make_preferred=True
        )

    await assert_copy_kept(core_client, result, preferred)
    assert result["preferred_changed"] is None


async def test_create_reports_a_refused_preferred_change_as_not_made(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Core refuses to make the new pipeline preferred, so preferred_changed is
    false: the change was provably not made."""

    def refuse(msg: dict[str, Any]) -> None:
        raise HomeAssistantError("refused")

    with before_handling(hass, "assist_pipeline/pipeline/set_preferred", refuse):
        result = await tool.ha_manage_pipeline(
            action="create", config={"name": "Copy"}, make_preferred=True
        )

    await assert_copy_kept(core_client, result, preferred)
    assert result["preferred_changed"] is False


async def test_create_reports_a_preferred_change_never_sent_as_not_made(
    monkeypatch: pytest.MonkeyPatch,
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Core takes the create; the command to make it preferred cannot leave
    the process, so preferred_changed is false: the change was provably not
    made."""
    with monkeypatch.context() as sends:

        def refuse_later_sends(msg: dict[str, Any]) -> None:
            sends.setattr(
                core_client,
                "send_websocket_message",
                AsyncMock(side_effect=HomeAssistantCommandNotSent("not sent")),
            )

        with before_handling(
            hass, "assist_pipeline/pipeline/create", refuse_later_sends
        ):
            result = await tool.ha_manage_pipeline(
                action="create", config={"name": "Copy"}, make_preferred=True
            )

    await assert_copy_kept(core_client, result, preferred)
    assert result["preferred_changed"] is False


async def test_delete_returns_the_settings_of_the_deleted_pipeline(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, agent_pipeline: str
) -> None:
    stored = await core_result(
        core_client, type="assist_pipeline/pipeline/get", pipeline_id=agent_pipeline
    )

    result = await tool.ha_manage_pipeline(action="delete", pipeline_id=agent_pipeline)

    assert result["deleted_pipeline"] == stored
    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")
    assert agent_pipeline not in {pipeline["id"] for pipeline in listed["pipelines"]}


async def test_a_create_that_got_no_answer_may_have_been_applied(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Called a plain connection failure, it would invite a second create."""
    with dropped_on(
        hass, "assist_pipeline/pipeline/create", await pooled_socket(core_client)
    ):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(action="create", config={"name": "Copy"})
        )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert body["status"] == "applied_but_unverified"
    assert body["name"] == "Copy"
    assert "action='list'" in body["error"]["suggestion"]


async def test_a_create_core_answered_too_late_is_reported_as_a_timeout(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    tool: AssistPipelineTools,
    preferred: str,
) -> None:
    """The client stopped waiting, so the error is a timeout."""
    async with unanswered(hass, "assist_pipeline/pipeline/create", monkeypatch):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(action="create", config={"name": "Late"})
        )

    assert body["error"]["code"] == "CONNECTION_TIMEOUT"
    assert body["status"] == "applied_but_unverified"


async def test_an_update_that_got_no_answer_is_a_plain_connection_failure(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Sending the same settings again changes nothing a lost update did."""
    with dropped_on(
        hass, "assist_pipeline/pipeline/update", await pooled_socket(core_client)
    ):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(
                action="update", pipeline_id=preferred, config={"name": "New"}
            )
        )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "status" not in body


async def test_a_create_never_sent_is_not_called_possibly_applied(
    monkeypatch: pytest.MonkeyPatch,
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
) -> None:
    """Core answers the read of the pipeline to copy; the create after it
    cannot leave the process."""

    def refuse_later_sends(msg: dict[str, Any]) -> None:
        monkeypatch.setattr(
            core_client,
            "send_websocket_message",
            AsyncMock(side_effect=HomeAssistantCommandNotSent("not sent")),
        )

    with before_handling(hass, "assist_pipeline/pipeline/get", refuse_later_sends):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(action="create", config={"name": "Copy"})
        )

    assert body["error"]["code"] == "CONNECTION_FAILED"
    assert "status" not in body


async def test_a_delete_that_got_no_answer_keeps_the_settings(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    agent_pipeline: str,
) -> None:
    """Core may have deleted the pipeline, which it cannot restore."""
    stored = await core_result(
        core_client, type="assist_pipeline/pipeline/get", pipeline_id=agent_pipeline
    )

    with dropped_on(
        hass, "assist_pipeline/pipeline/delete", await pooled_socket(core_client)
    ):
        body = await rejected_call_body(
            tool.ha_manage_pipeline(action="delete", pipeline_id=agent_pipeline)
        )

    assert body["status"] == "applied_but_unverified"
    assert body["deleted_pipeline"] == stored


async def test_delete_passes_core_keeping_the_preferred_pipeline_through(
    tool: AssistPipelineTools, preferred: str
) -> None:
    body = await rejected_call_body(
        tool.ha_manage_pipeline(action="delete", pipeline_id=preferred)
    )

    assert body["ha_error_code"] == "not_allowed"
    assert "set_preferred" in body["error"]["suggestion"]


async def test_delete_of_a_conversation_agent_gets_no_preferred_pipeline_hint(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """Core reads an agent's id as a pipeline but has none stored to delete."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="delete", pipeline_id=conversation.HOME_ASSISTANT_AGENT
        )
    )

    assert body["ha_error_code"] == "not_found"
    assert "set_preferred" not in str(body)


async def test_options_lists_what_cores_pipeline_fields_accept(
    tool: AssistPipelineTools, core_client: HomeAssistantClient, preferred: str
) -> None:
    result = await tool.ha_manage_pipeline(action="options", language="en")

    assert result["languages"] == await core_result(
        core_client, type="assist_pipeline/language/list"
    )
    assert result["conversation_agents"] == await core_result(
        core_client, type="conversation/agent/list", language="en"
    )
    assert result["stt_engines"] == await core_result(
        core_client, type="stt/engine/list", language="en"
    )
    assert result["tts_engines"] == await core_result(
        core_client, type="tts/engine/list", language="en"
    )
    assert conversation.HOME_ASSISTANT_AGENT in {
        agent["id"] for agent in result["conversation_agents"]["agents"]
    }


class _Voices(tts.TextToSpeechEntity):
    """A text-to-speech engine as an integration provides one."""

    _attr_name = "Voices"
    _attr_default_language = "en"

    def __init__(self) -> None:
        self._attr_supported_languages = ["en"]

    def async_get_supported_voices(self, language: str) -> list[tts.Voice] | None:
        return [tts.Voice("ryan", "Ryan")] if language == "en" else None

    def get_tts_audio(
        self, message: str, language: str, options: dict[str, Any]
    ) -> tts.TtsAudioType:
        return None, None


class _Jarvis(wake_word.WakeWordDetectionEntity):
    """A wake word engine as an integration provides one."""

    _attr_name = "Jarvis"

    async def get_supported_wake_words(self) -> list[wake_word.WakeWord]:
        return [wake_word.WakeWord(id="jarvis", name="Jarvis")]

    async def _async_process_audio_stream(
        self, stream: AsyncIterable[tuple[bytes, int]], wake_word_id: str | None
    ) -> wake_word.DetectionResult | None:
        return None


@pytest.mark.parametrize(
    ("domain", "entity", "request_", "key", "command"),
    [
        pytest.param(
            tts.DOMAIN,
            _Voices(),
            {"engine_id": "tts.voices", "language": "en"},
            "tts_voices",
            {"type": "tts/engine/voices", "engine_id": "tts.voices", "language": "en"},
            id="tts-voices",
        ),
        pytest.param(
            wake_word.DOMAIN,
            _Jarvis(),
            {"engine_id": "wake_word.jarvis"},
            "wake_words",
            {"type": "wake_word/info", "entity_id": "wake_word.jarvis"},
            id="wake-words",
        ),
        pytest.param(
            wake_word.DOMAIN,
            _Jarvis(),
            {"engine_id": "wake_word.jarvis", "language": "en"},
            "wake_words",
            {"type": "wake_word/info", "entity_id": "wake_word.jarvis"},
            id="wake-words-with-a-language",
        ),
    ],
)
async def test_options_lists_what_an_engine_offers(
    hass: HomeAssistant,
    tool: AssistPipelineTools,
    core_client: HomeAssistantClient,
    preferred: str,
    domain: str,
    entity: Any,
    request_: dict[str, str],
    key: str,
    command: dict[str, str],
) -> None:
    # Both components add entities only from a config entry.
    async def forward(hass: HomeAssistant, entry: ConfigEntry) -> None:
        await hass.config_entries.async_forward_entry_setups(entry, [domain])

    mock_integration(hass, MockModule("test", async_setup_entry=forward))
    mock_platform(hass, "test.config_flow")
    setup_test_component_platform(hass, domain, [entity], from_config_entry=True)
    assert await async_setup_component(hass, domain, {})
    entry = MockConfigEntry(domain="test")
    entry.add_to_hass(hass)
    with mock_config_flow("test", ConfigFlow):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    result = await tool.ha_manage_pipeline(action="options", **request_)

    assert result[key] == await core_result(core_client, **command)


async def test_runs_reads_the_record_core_kept_of_a_run(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    await tool.ha_manage_pipeline(
        action="process",
        sentence="turn on the kitchen light",
        pipeline_id=agent_pipeline,
    )

    listed = await tool.ha_manage_pipeline(action="runs", pipeline_id=agent_pipeline)
    (run,) = listed["pipeline_runs"]
    read = await tool.ha_manage_pipeline(
        action="runs", pipeline_id=agent_pipeline, run_id=run["pipeline_run_id"]
    )

    assert read["run_id"] == run["pipeline_run_id"]
    kinds = [event["type"] for event in read["events"]]
    assert kinds[0] == "run-start"
    assert "intent-end" in kinds
    assert kinds[-1] == "run-end"


async def test_runs_reads_the_runs_core_kept_of_a_deleted_pipeline(
    tool: AssistPipelineTools, agent_pipeline: str
) -> None:
    """Core drops a deleted pipeline's settings but keeps its run records."""
    await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )
    await tool.ha_manage_pipeline(action="delete", pipeline_id=agent_pipeline)

    listed = await tool.ha_manage_pipeline(action="runs", pipeline_id=agent_pipeline)
    (run,) = listed["pipeline_runs"]
    read = await tool.ha_manage_pipeline(
        action="runs", pipeline_id=agent_pipeline, run_id=run["pipeline_run_id"]
    )

    assert read["events"][0]["type"] == "run-start"


async def test_runs_passes_core_not_knowing_the_pipeline_through(
    tool: AssistPipelineTools, preferred: str
) -> None:
    """Core lists no runs for an unknown id rather than refusing it."""
    body = await rejected_call_body(
        tool.ha_manage_pipeline(action="runs", pipeline_id="voice")
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"


async def test_runs_lists_none_for_a_pipeline_that_has_not_run(
    tool: AssistPipelineTools, preferred: str
) -> None:
    result = await tool.ha_manage_pipeline(action="runs", pipeline_id=preferred)

    assert result["pipeline_runs"] == []


async def test_runs_points_a_run_core_no_longer_holds_to_the_list(
    tool: AssistPipelineTools, agent: RecordingAgent, agent_pipeline: str
) -> None:
    """Core keeps runs in memory only, so a run id can outlive its record."""
    await tool.ha_manage_pipeline(
        action="process", sentence="turn on the light", pipeline_id=agent_pipeline
    )

    body = await rejected_call_body(
        tool.ha_manage_pipeline(
            action="runs", pipeline_id=agent_pipeline, run_id="01JGONE"
        )
    )

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "omit run_id" in body["error"]["suggestion"]
