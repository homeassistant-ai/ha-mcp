"""Core tool metadata and results for the LLM API's tools (#1745).

Core's ``llm.Tool`` carries ``title``, ``annotations`` and ``integration``, and
a call answers with ``llm.ToolResult``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from homeassistant.helpers import llm

from .const import DOMAIN

if TYPE_CHECKING:
    from homeassistant.util.json import JsonObjectType

# MCP hint -> llm.ToolAnnotations field.
_HINT_FIELDS = (
    ("readOnlyHint", "read_only"),
    ("destructiveHint", "destructive"),
    ("idempotentHint", "idempotent"),
    ("openWorldHint", "open_world"),
)


def declare_metadata(
    tool: llm.Tool, *, title: str | None, hints: dict[str, Any] | None
) -> None:
    """Set the tool metadata; a hint left out keeps Core's safe default."""
    tool.integration = DOMAIN
    tool.title = title
    if hints:
        tool.annotations = llm.ToolAnnotations(
            **{field: hints[hint] for hint, field in _HINT_FIELDS if hint in hints}
        )


def tool_result(data: JsonObjectType, *, error: bool) -> llm.ToolResult:
    """Wrap a result in ``llm.ToolResult``."""
    return llm.ToolResult(data=data, error=error)


def forwarded_result(result: Any) -> JsonObjectType:
    """A server's ``CallToolResult`` as the agent gets it.

    Dumped by alias (2.x fields are snake_case) with ``meta`` at its 1.x key,
    so both SDK lines hand agents the same keys. A text block holding only
    ``structuredContent``'s JSON is dropped: the agent would otherwise carry
    the result twice through every later turn (#3249).
    """
    dumped = result.model_dump(exclude_unset=True, exclude_none=True, by_alias=True)
    _meta_as_field_name(dumped)
    if "structuredContent" in dumped and "content" in dumped:
        structured = _canonical_json(dumped["structuredContent"])
        dumped["content"] = [
            block
            for block in dumped["content"]
            if _text_block_json(block) != structured
        ]
    return cast("JsonObjectType", dumped)


def _meta_as_field_name(dumped: dict[str, Any]) -> None:
    """Rename ``_meta`` to ``meta`` on the SDK models only, never in tool payloads."""
    models: list[Any] = [dumped]
    for block in dumped.get("content", []):
        models += [block, block.get("resource") if isinstance(block, dict) else None]
    for model in models:
        if isinstance(model, dict) and "_meta" in model:
            model["meta"] = model.pop("_meta")


def _text_block_json(block: Any) -> str | None:
    """A bare text block's JSON in canonical form; None for any other block."""
    if not isinstance(block, dict) or block.keys() != {"type", "text"}:
        return None
    if block["type"] != "text":
        return None
    try:
        return _canonical_json(json.loads(block["text"]))
    except ValueError:
        return None


def _canonical_json(value: Any) -> str:
    # Compared as text, not with ==, so true is not taken for 1 nor 1.0 for 1.
    return json.dumps(value, sort_keys=True)


def tool_hints(tool: Any) -> dict[str, Any] | None:
    """The tool's MCP annotations by wire name, on either SDK line."""
    annotations = getattr(tool, "annotations", None)
    if annotations is None:
        return None
    return cast(
        "dict[str, Any]", annotations.model_dump(by_alias=True, exclude_none=True)
    )


def tool_title(tool: Any) -> str | None:
    """The server's display title: ``title``, else ``annotations.title``."""
    return getattr(tool, "title", None) or (tool_hints(tool) or {}).get("title")
