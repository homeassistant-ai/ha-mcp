"""What a WebSocket frame may show in the log.

Debug lines print whole frames, so the fields below are masked in a copy
before a frame is logged; the client keeps handling the original.
"""

from __future__ import annotations

import logging
from typing import Any

from ..log_masking import mask_refused_values, mask_service_speech

# The vendored websockets client logs raw frames and the handshake headers (the
# token, or an app's ingress session cookie) at DEBUG, past the masking below.
# Clients hand it this logger, which stays at INFO.
WIRE_LOGGER = logging.getLogger(f"{__name__}.wire")
WIRE_LOGGER.setLevel(logging.INFO)

# Field names whose value must never reach the log, matched case-insensitively
# wherever they appear in a logged frame: the approval PIN of the approval-response
# event (issue #2502), the PIN Google Assistant asks for before it opens a secure
# device, an app's ingress session, the user's words that Assist's intent-start,
# stt-end and tts-start echo (the typed sentence, a spoken one's transcript, the text
# to speak), the speech, speech_slots and reprompt of a conversation answer, the
# sentence assist_satellite.ask_question heard, the sentences the built-in agent's
# match debug takes with the words of them it answers with (slots and details of a
# match, unmatched_slots of a near miss), and a run's chat log deltas. Without this,
# turning on debug logging would write any of them into Home Assistant's log in clear
# text.
_REDACTED_LOG_FIELDS = frozenset(
    {
        "pin",
        "google_secure_devices_pin",
        "session",
        "intent_input",
        "stt_output",
        "tts_input",
        "sentences",
        "slots",
        "details",
        "unmatched_slots",
        "chat_log_delta",
        "speech",
        "speech_slots",
        "reprompt",
        "sentence",
    }
)
_REDACTED_PLACEHOLDER = "<redacted>"
#: The roles of a chat log's messages. Such a message is masked whole: it holds
#: the agent's prompt, the user's words, an answer quoting them, or a tool call
#: made from them. A tuple, as another frame's ``role`` may be unhashable.
_CHAT_ROLES = ("system", "user", "assistant", "tool_result")
#: The field holding user speech in a command Assist sends it in, under a name
#: too common to mask everywhere.
_SPEECH_FIELDS = {"assist_pipeline/run": "input", "conversation/process": "text"}


def _redacted_for_log(value: Any) -> Any:
    """A copy of ``value`` with ``_REDACTED_LOG_FIELDS`` and chat messages masked.

    Only for logging: the caller keeps handling the original, so redaction
    cannot change what the client does with a frame -- verification still
    sees the real PIN. Containers are rebuilt rather than mutated for the
    same reason. Anything that is not a dict or a list is returned as it
    is, which is why this stays cheap enough to run per frame; the caller
    runs it only when DEBUG is actually enabled.
    """
    if isinstance(value, dict):
        if value.get("role") in _CHAT_ROLES:
            return _REDACTED_PLACEHOLDER
        return {
            key: (
                _REDACTED_PLACEHOLDER
                if isinstance(key, str) and key.lower() in _REDACTED_LOG_FIELDS
                else _redacted_for_log(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redacted_for_log(item) for item in value]
    return value


def refusal_for_log(message: str) -> str:
    """Core's refusal to log, without the values Core appends: one can hold a
    secret whatever field Core names. The caller gets the whole message."""
    return mask_refused_values(message, _REDACTED_PLACEHOLDER)


def frame_for_log(frame: Any) -> Any:
    """A copy of ``frame`` to log: secret fields, a command's speech, the speech in
    an Assist service call's data and the values a refusal repeats masked."""
    if not isinstance(frame, dict):
        return _redacted_for_log(frame)
    error = frame.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        error = {**error, "message": refusal_for_log(error["message"])}
        frame = {**frame, "error": error}
    if frame.get("type") in _SPEECH_FIELDS:
        frame = {**frame, _SPEECH_FIELDS[frame["type"]]: _REDACTED_PLACEHOLDER}
    elif "service_data" in frame:
        # Core's call_service or the component's ha_mcp_tools/call_service.
        frame = {
            **frame,
            "service_data": mask_service_speech(
                frame.get("domain"), frame["service_data"], _REDACTED_PLACEHOLDER
            ),
        }
    return _redacted_for_log(frame)
