"""Read a tool result payload and the state record inside it."""

from __future__ import annotations

import json
from typing import Any


def payload(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        return structured
    parsed = json.loads(result.content[0].text)
    assert isinstance(parsed, dict)
    return parsed


def state(result: Any) -> dict[str, Any]:
    record = payload(result)["data"]
    assert isinstance(record, dict)
    return record
