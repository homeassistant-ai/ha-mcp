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
        return llm.ToolResult(data={})


class LooseTool(SortTool):
    """A tool that names no integration, which Core allows."""

    name = "count"
    title = "Tally"
    description = "Adds up the jars."
    integration = None


@dataclass(slots=True, kw_only=True)
class MadeUpAPI(llm.API):
    """An LLM API that can fail to build, or bring its own serializer."""

    error: Exception | None = None
    serializer: Callable[[Any], Any] | None = None

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        if self.error is not None:
            raise self.error
        return llm.APIInstance(
            api=self,
            api_prompt="",
            llm_context=llm_context,
            tools=[SortTool(), LooseTool()],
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
