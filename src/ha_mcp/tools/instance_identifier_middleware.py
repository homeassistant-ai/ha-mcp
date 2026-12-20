"""Map instance-prefixed tool calls onto the canonical ``ha_*`` names."""

from __future__ import annotations

import json
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import NotFoundError, ToolError
from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)

from ..instance_identifier import (
    canonical_tool_name,
    configured_instance_identifier,
    rewrite_tool_names,
    rewrite_tool_names_in,
    use_instance_identifier,
)
from ..tool_dispatch import CALL_PROXY_META_TOOLS

_SEARCH_TOOL = "ha_search_tools"
_SKILL_TOOL = "ha_get_skill_guide"
_OVERVIEW_TOOL = "ha_get_overview"
_GUIDANCE_RESULTS = frozenset({_SEARCH_TOOL, _SKILL_TOOL, _OVERVIEW_TOOL})


def _as_arguments(arguments: Any) -> Any:
    """Parse a JSON-object argument string; leave every other value alone."""
    if not isinstance(arguments, str):
        return arguments
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError, RecursionError:
        # Deep nesting raises RecursionError rather than JSONDecodeError.
        # Leave the original string so downstream validation can refuse it.
        return arguments
    return parsed if isinstance(parsed, dict) else arguments


def _canonicalize_proxy_envelope(arguments: dict[str, Any]) -> dict[str, Any]:
    """Canonicalize a proxy ``name``, and a nested name only inside another proxy."""
    if not isinstance(arguments.get("name"), str):
        return arguments
    target = canonical_tool_name(arguments["name"])
    updated = {**arguments, "name": target}
    if target not in CALL_PROXY_META_TOOLS:
        return updated
    nested = _as_arguments(updated.get("arguments"))
    if isinstance(nested, dict) and isinstance(nested.get("name"), str):
        nested = {**nested, "name": canonical_tool_name(nested["name"])}
    if nested is not updated.get("arguments"):
        updated = {**updated, "arguments": nested}
    return updated


def _canonicalize_arguments(tool_name: str, arguments: Any) -> Any:
    """Rewrite proxy and search name arguments to canonical tool names."""
    if tool_name in CALL_PROXY_META_TOOLS:
        arguments = _as_arguments(arguments)
    if not isinstance(arguments, dict):
        return arguments
    updated = arguments
    if tool_name in CALL_PROXY_META_TOOLS:
        updated = _canonicalize_proxy_envelope(arguments)
    if tool_name == _SEARCH_TOOL and isinstance(arguments.get("tools"), list):
        updated = {
            **updated,
            "tools": [
                canonical_tool_name(item) if isinstance(item, str) else item
                for item in arguments["tools"]
            ],
        }
    return updated


def _rewrite_skill_payload(payload: dict[str, Any]) -> dict[str, Any]:
    rewritten = dict(payload)
    for key in ("how_to_use", "skill_content_hint", "description", "content"):
        if isinstance(rewritten.get(key), str):
            rewritten[key] = rewrite_tool_names(rewritten[key])
    return rewritten


def _rewrite_overview_payload(payload: dict[str, Any]) -> dict[str, Any]:
    discovery = payload.get("tool_discovery")
    if discovery is None:
        return payload
    return {**payload, "tool_discovery": rewrite_tool_names_in(discovery)}


def _rewrite_guidance_text(tool_name: str, text: str) -> str:
    """Rewrite tool names in a skill or overview text block when it is JSON."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return rewrite_tool_names(text) if tool_name == _SKILL_TOOL else text
    if not isinstance(parsed, dict):
        return text
    if tool_name == _OVERVIEW_TOOL:
        rewritten = _rewrite_overview_payload(parsed)
        return text if rewritten is parsed else json.dumps(rewritten)
    if tool_name == _SKILL_TOOL:
        return json.dumps(_rewrite_skill_payload(parsed))
    return text


def _rewrite_error_guidance(error: dict[str, Any]) -> dict[str, Any]:
    """Rewrite tool names in structured error guidance, leaving input context alone."""
    rewritten = dict(error)
    for key in ("message", "details", "suggestion", "suggestions", "hint", "hints"):
        if key in rewritten:
            rewritten[key] = rewrite_tool_names_in(rewritten[key])
    return rewritten


def _rewrite_error_text(text: str) -> str:
    """Rewrite tool-name guidance in a ToolError, preserving submitted input fields."""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError, RecursionError:
        return rewrite_tool_names(text)
    if not isinstance(parsed, dict) or not isinstance(parsed.get("error"), dict):
        return rewrite_tool_names(text)
    rewritten = _rewrite_error_guidance(parsed["error"])
    if rewritten == parsed["error"]:
        return text
    return json.dumps({**parsed, "error": rewritten})


def _rewrite_guidance(tool_name: str, result: Any) -> Any:
    """Rewrite tool-name guidance, leaving Home Assistant payloads untouched."""
    if tool_name not in _GUIDANCE_RESULTS:
        return result
    structured = getattr(result, "structured_content", None)
    if tool_name == _SEARCH_TOOL and structured is not None:
        result.structured_content = rewrite_tool_names_in(structured)
    elif isinstance(structured, dict) and tool_name == _OVERVIEW_TOOL:
        result.structured_content = _rewrite_overview_payload(structured)
    elif isinstance(structured, dict) and tool_name == _SKILL_TOOL:
        result.structured_content = _rewrite_skill_payload(structured)
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if not isinstance(text, str):
            continue
        if tool_name == _SEARCH_TOOL:
            block.text = rewrite_tool_names(text)
        else:
            block.text = _rewrite_guidance_text(tool_name, text)
    return result


class InstanceIdentifierMiddleware(Middleware):
    """Accept ``ha<digit>_*`` calls and keep later middleware on ``ha_*`` names."""

    def __init__(self, digit: str | None = None) -> None:
        self.digit = configured_instance_identifier() if digit is None else digit

    async def on_list_tools(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        with use_instance_identifier(self.digit):
            return await call_next(context)

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        with use_instance_identifier(self.digit):
            if not self.digit:
                return await call_next(context)

            called = context.message.name
            canonical = canonical_tool_name(called)
            arguments = _canonicalize_arguments(canonical, context.message.arguments)
            if canonical != called or arguments is not context.message.arguments:
                context = context.copy(
                    message=context.message.model_copy(
                        update={"name": canonical, "arguments": arguments}
                    )
                )
            try:
                result = await call_next(context)
            except ToolError as exc:
                raise ToolError(
                    _rewrite_error_text(str(exc)),
                    log_level=exc.log_level,
                ) from exc
            except NotFoundError as exc:
                raise NotFoundError(_rewrite_error_text(str(exc))) from exc
            return _rewrite_guidance(canonical, result)
