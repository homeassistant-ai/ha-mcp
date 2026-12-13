"""What a WebSocket frame shows in the log: which frame it was, not what it holds."""

from __future__ import annotations

import logging
from typing import Any

# The vendored websockets client logs raw frames and the handshake headers (the
# token, or an app's ingress session cookie) at DEBUG. Clients hand it this
# logger, which stays at INFO.
WIRE_LOGGER = logging.getLogger(f"{__name__}.wire")
WIRE_LOGGER.setLevel(logging.INFO)


def frame_for_log(frame: Any) -> Any:
    """The envelope of ``frame``: its id, type, the service it calls, its outcome
    and Core's error code.

    Any other field can hold a PIN, a token or what a user said, and an error
    message repeats the value it refuses; which do is the integrations' to know.
    """
    if not isinstance(frame, dict):
        return type(frame).__name__
    envelope = ("id", "type", "domain", "service", "success")
    shown = {key: frame[key] for key in envelope if key in frame}
    if isinstance(error := frame.get("error"), dict):
        shown["error_code"] = error.get("code")
    return shown
