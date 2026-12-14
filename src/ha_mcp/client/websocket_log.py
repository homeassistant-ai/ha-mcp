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
    """The id and type of ``frame``, and the error code of Core's answer.

    Any other field, whatever its name, can hold a PIN, a token or what a user
    said; only the integrations know which. Core's error message can repeat the
    value it refused.
    """
    if not isinstance(frame, dict):
        return type(frame).__name__
    shown = {key: frame[key] for key in ("id", "type") if key in frame}
    if shown.get("type") == "result" and isinstance(error := frame.get("error"), dict):
        shown["error_code"] = error.get("code")
    return shown
