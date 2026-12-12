"""What Core's own code says about an Assist run, for ``ha_mcp_tools/assist_run``.

``assist_pipeline/run`` takes a start stage that waits for audio, and streams
an agent's text in pieces. Which stages those are and which fields hold the
text stand only in Core's schema and types, not in its WebSocket API.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, get_type_hints

from .core_contract import schema_errors

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WS_ASSIST_RUN = "ha_mcp_tools/assist_run"
CAPABILITY = "assist_run"
_RUN = "assist_pipeline/run"


def assist_run(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The start stages whose input needs an audio ``sample_rate``, by asking
    the registered schema, and the text fields of a streamed assistant message,
    by their type."""
    entry = (hass.data.get("websocket_api") or {}).get(_RUN)
    if entry is None:
        # Core itself refuses the run as an unknown command.
        return {"audio_start_stages": [], "text_fields": []}
    from homeassistant.components.assist_pipeline import PipelineStage
    from homeassistant.components.conversation.chat_log import (
        AssistantContentDeltaDict,
    )

    def needs_audio(stage: str) -> bool:
        run = {"start_stage": stage, "end_stage": stage, "input": {}}
        errors = schema_errors(entry[1], {"id": 1, "type": _RUN, **run})
        return any("sample_rate" in error["path"] for error in errors)

    return {
        "audio_start_stages": [s.value for s in PipelineStage if needs_audio(s.value)],
        "text_fields": [
            name
            for name, hint in get_type_hints(AssistantContentDeltaDict).items()
            if hint == str | None
        ],
    }


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) row websocket_api registers; no prep."""
    return [({vol.Required("type"): WS_ASSIST_RUN}, assist_run, None)]
