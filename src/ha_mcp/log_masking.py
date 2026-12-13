"""The masking the debug log and the usage log share: the speech in the service
calls of Assist, and the value Core repeats when it refuses it."""

from __future__ import annotations

import re
from typing import Any

# Core ends each line of a schema refusal with the value it refused, cut at 500
# characters: "expected str at 'text'. Got ['unlock the door']".
_REFUSED_VALUE = re.compile(r"(\. Got ).*")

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


def mask_refused_values(message: str, placeholder: str) -> str:
    """Core's refusal without the values it repeats."""
    return _REFUSED_VALUE.sub(rf"\g<1>{placeholder}", message)
