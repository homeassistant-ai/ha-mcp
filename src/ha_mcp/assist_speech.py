"""The speech in the service calls of Assist, masked in what is logged."""

from __future__ import annotations

from typing import Any

#: By service domain, the text fields of its service data that hold what a user
#: said, what a satellite or speaker says or what the agent is told about it. Most
#: names are too common to mask in every call.
_SERVICE_SPEECH_FIELDS = {
    "assist_satellite": (
        "message",
        "start_message",
        "question",
        "extra_system_prompt",
    ),
    "conversation": ("text",),
    "tts": ("message",),
}


def mask_service_speech(domain: Any, data: Any, placeholder: str) -> Any:
    """``data`` of a service call with its speech masked, in a copy."""
    fields = _SERVICE_SPEECH_FIELDS.get(str(domain).lower(), ())
    if not isinstance(data, dict):
        return data
    return {key: placeholder if key in fields else value for key, value in data.items()}
