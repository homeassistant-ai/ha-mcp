"""Core's Assist pipelines for the ha_manage_pipeline tests: a conversation
agent registered the way an integration registers one, Core's preferred
pipeline and a stored pipeline asking that agent."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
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
        # Set to hold each turn until the event is set, as a slow agent does.
        self.held: asyncio.Event | None = None

    @property
    def supported_languages(self) -> Literal["*"]:
        return MATCH_ALL

    async def async_process(
        self, user_input: conversation.ConversationInput
    ) -> conversation.ConversationResult:
        self.inputs.append(user_input)
        if self.held is not None:
            await self.held.wait()
        response = intent.IntentResponse(language=user_input.language)
        self.reply(response)
        return conversation.ConversationResult(
            response=response,
            conversation_id=user_input.conversation_id or "01JABCDEF",
            # Not Core's own False default, so the result shows it was passed on.
            continue_conversation=True,
        )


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


async def point_pipeline_at(
    client: HomeAssistantClient, pipeline_id: str, conversation_engine: str
) -> None:
    """Store a pipeline with another conversation agent, the rest unchanged."""
    stored = await stored_pipeline(client, pipeline_id)
    await core_result(
        client,
        **{key: value for key, value in stored.items() if key != "id"}
        | {"conversation_engine": conversation_engine},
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
