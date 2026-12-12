"""Core's Assist pipelines for the ha_manage_pipeline tests: a conversation
agent registered the way an integration registers one, Core's preferred
pipeline and a stored pipeline asking that agent."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from typing import Any, Literal

import pytest
from homeassistant.components import conversation
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import intent
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools.tools_assist_pipeline import AssistPipelineTools

KITCHEN = intent.IntentResponseTarget(
    name="Kitchen light",
    type=intent.IntentResponseTargetType.ENTITY,
    id="light.kitchen",
)
HALLWAY = intent.IntentResponseTarget(
    name="Hallway light",
    type=intent.IntentResponseTargetType.ENTITY,
    id="light.hallway",
)


def turned_on_the_kitchen_light(response: intent.IntentResponse) -> None:
    response.async_set_speech("Turned on the light")
    response.async_set_results([KITCHEN])


def partly_failed(response: intent.IntentResponse) -> None:
    response.async_set_speech("Turned on the lights")
    response.async_set_results([KITCHEN], [HALLWAY])


def crashed(response: intent.IntentResponse) -> None:
    raise RuntimeError("agent crashed")


class RecordingAgent(conversation.AbstractConversationAgent):
    """A conversation agent as an integration registers one: it records each
    input Core hands it and answers through ``reply``."""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id
        self.inputs: list[conversation.ConversationInput] = []
        self.reply: Callable[[intent.IntentResponse], None] = (
            turned_on_the_kitchen_light
        )
        # Streamed to the chat log before the answer, as an LLM integration does.
        self.deltas: list[Any] = []
        # Set to hold each turn until the event is set, as a slow agent does.
        self.held: asyncio.Event | None = None
        self.cancelled = False

    @property
    def supported_languages(self) -> Literal["*"]:
        return MATCH_ALL

    async def async_process(
        self, user_input: conversation.ConversationInput
    ) -> conversation.ConversationResult:
        self.inputs.append(user_input)
        if self.deltas:
            chat_log = conversation.chat_log.current_chat_log.get()
            assert chat_log is not None
            async for _ in chat_log.async_add_delta_content_stream(
                self.agent_id, self._stream()
            ):
                pass
        if self.held is not None:
            try:
                await self.held.wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        response = intent.IntentResponse(language=user_input.language)
        self.reply(response)
        return conversation.ConversationResult(
            response=response,
            conversation_id=user_input.conversation_id or "01JABCDEF",
            # Not Core's own False default, so the result shows it was passed on.
            continue_conversation=True,
        )

    async def _stream(self) -> AsyncGenerator[Any]:
        for delta in self.deltas:
            yield delta


@pytest.fixture
def tool(core_client: HomeAssistantClient) -> AssistPipelineTools:
    return AssistPipelineTools(core_client)


@pytest.fixture
async def agent(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> RecordingAgent:
    """Core's conversation API with a registered agent besides the built-in one."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    entry = MockConfigEntry(domain="recording_agent")
    entry.add_to_hass(hass)
    recording = RecordingAgent(entry.entry_id)
    conversation.async_set_agent(hass, entry, recording)
    return recording


async def core_result(client: HomeAssistantClient, **message: Any) -> Any:
    reply = await client.send_websocket_message(message)
    assert reply["success"], reply
    return reply["result"]


async def stored_pipeline(
    client: HomeAssistantClient, pipeline_id: str | None = None
) -> Any:
    """Core's copy of a pipeline, or of its preferred one."""
    ids = {} if pipeline_id is None else {"pipeline_id": pipeline_id}
    return await core_result(client, type="assist_pipeline/pipeline/get", **ids)


async def update_pipeline(
    client: HomeAssistantClient, pipeline_id: str, **changes: str
) -> None:
    """Store a pipeline with ``changes``, the rest unchanged."""
    stored = await stored_pipeline(client, pipeline_id)
    await core_result(
        client,
        **{key: value for key, value in stored.items() if key != "id"} | changes,
        type="assist_pipeline/pipeline/update",
        pipeline_id=pipeline_id,
    )


@pytest.fixture
async def preferred(hass: HomeAssistant, core_client: HomeAssistantClient) -> str:
    """Core's Assist pipelines; returns the id of the one it creates and prefers."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "assist_pipeline", {})
    listed = await core_result(core_client, type="assist_pipeline/pipeline/list")
    return str(listed["preferred_pipeline"])


@pytest.fixture
async def agent_pipeline(
    core_client: HomeAssistantClient, agent: RecordingAgent, preferred: str
) -> str:
    """A stored pipeline whose conversation engine is the recording agent."""
    stored = await stored_pipeline(core_client)
    created = await core_result(
        core_client,
        **{
            **{key: value for key, value in stored.items() if key != "id"},
            "type": "assist_pipeline/pipeline/create",
            "name": "Recording",
            "conversation_engine": agent.agent_id,
        },
    )
    return str(created["id"])
