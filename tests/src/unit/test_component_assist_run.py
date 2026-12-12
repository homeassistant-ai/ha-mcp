"""``ha_mcp_tools/assist_run`` on Core's own Assist pipelines, over a real
WebSocket connection."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from ._component_core import ws_result


async def test_names_cores_audio_stages_and_text_fields(
    hass: HomeAssistant, component_ws: Any
) -> None:
    """The stages Core's run hands a binary handler for audio, and the fields an
    agent streams text in, not the role, the tool calls or the native content."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "assist_pipeline", {})

    assert await ws_result(component_ws, "ha_mcp_tools/assist_run") == {
        "audio_start_stages": ["wake_word", "stt"],
        "text_fields": ["content", "thinking_content"],
    }


async def test_without_assist_pipelines_there_is_nothing_to_name(
    component_ws: Any,
) -> None:
    assert await ws_result(component_ws, "ha_mcp_tools/assist_run") == {
        "audio_start_stages": [],
        "text_fields": [],
    }
