"""Shared helpers for the tests of Core's LLM APIs (``llm_api``, ``llm_tools``)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockModule, mock_integration


def llm_context() -> llm.LLMContext:
    """The context a conversation agent hands Core's LLM API."""
    return llm.LLMContext(
        platform="test",
        context=None,
        language="en",
        assistant="conversation",
        device_id=None,
    )


def registered_apis(hass: HomeAssistant) -> dict[str, Any]:
    """The LLM APIs registered in Core's registry for ``hass``, by id."""
    return {api.id: api for api in llm.async_get_apis(hass)}


async def set_up_core_apis(hass: HomeAssistant) -> None:
    """Core's own LLM APIs, ``assist`` and ``homeassistant``."""
    for domain in ("llm", "homeassistant"):
        assert await async_setup_component(hass, domain, {})


class SortTool(llm.Tool):
    """A tool of the made-up integration."""

    name = "sort"
    title = "Arrange"
    description = "Tidies the pantry."
    integration: str | None = "made_up"
    parameters = vol.Schema(
        {
            vol.Optional("shelves"): [vol.In(["top", "bottom"])],
            vol.Optional("limit"): vol.Maybe(int),
        }
    )

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        user = llm_context.context.user_id if llm_context.context else None
        return llm.ToolResult(data={"sorted": tool_input.tool_args, "user_id": user})


class LooseTool(SortTool):
    """A tool that only reads and names no integration, which Core allows."""

    name = "count"
    title = "Tally"
    description = "Adds up the jars."
    integration = None
    annotations = llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )


class SpoiledTool(SortTool):
    """A tool whose result is an error."""

    name = "taste"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        return llm.ToolResult(data={"error": "the jam went off"}, error=True)


class TippedTool(SortTool):
    """A tool that raises what no Core tool raises."""

    name = "stack"

    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> llm.ToolResult:
        raise ValueError("the shelf tipped over")


class UsersTool(LooseTool):
    """The user listing of another Home Assistant, relayed by an MCP server."""

    name = "config__list_users"


def relayed_users_tool() -> llm.Tool:
    """``UsersTool`` as Core's MCP client registers it: under the server's name."""
    return llm.NamespacedTool("cabin", UsersTool())


@dataclass(slots=True, kw_only=True)
class MadeUpAPI(llm.API):
    """An LLM API that can fail to build, or bring its own serializer, prompt
    or tools."""

    error: Exception | None = None
    serializer: Callable[[Any], Any] | None = None
    prompt: str = ""
    tools: tuple[llm.Tool, ...] = (SortTool(), LooseTool())

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        if self.error is not None:
            raise self.error
        return llm.APIInstance(
            api=self,
            api_prompt=self.prompt,
            llm_context=llm_context,
            tools=list(self.tools),
            custom_serializer=self.serializer,
        )


async def set_up_made_up_api(hass: HomeAssistant, **behaviour: Any) -> None:
    """Set up the integration ``made_up``, which registers a ``MadeUpAPI``."""

    async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
        llm.async_register_api(
            hass, MadeUpAPI(hass=hass, id="made_up", name="Made up", **behaviour)
        )
        return True

    mock_integration(hass, MockModule("made_up", async_setup=async_setup))
    assert await async_setup_component(hass, "made_up", {})
