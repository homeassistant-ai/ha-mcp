"""Map instance-prefixed tool calls onto the canonical ``ha_*`` names."""

from __future__ import annotations

from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import NotFoundError, ToolError
from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)

from ..instance_identifier import (
    canonical_tool_name,
    instance_digit,
    rewrite_tool_names,
    rewrite_tool_names_in,
)
from ..tool_dispatch import CALL_PROXY_META_TOOLS

_SEARCH_TOOL = "ha_search_tools"


def _canonicalize_arguments(tool_name: str, arguments: Any) -> Any:
    """Rewrite proxy and search name arguments to canonical tool names."""
    if not isinstance(arguments, dict):
        return arguments
    updated = arguments
    if tool_name in CALL_PROXY_META_TOOLS and isinstance(arguments.get("name"), str):
        updated = {**updated, "name": canonical_tool_name(arguments["name"])}
        nested = updated.get("arguments")
        if isinstance(nested, dict) and isinstance(nested.get("name"), str):
            updated = {
                **updated,
                "arguments": {
                    **nested,
                    "name": canonical_tool_name(nested["name"]),
                },
            }
    if tool_name == _SEARCH_TOOL and isinstance(arguments.get("tools"), list):
        updated = {
            **updated,
            "tools": [
                canonical_tool_name(item) if isinstance(item, str) else item
                for item in arguments["tools"]
            ],
        }
    return updated


def _rewrite_result(result: Any) -> Any:
    """Rewrite tool-name tokens in a model-facing tool result."""
    structured = getattr(result, "structured_content", None)
    if structured is not None:
        result.structured_content = rewrite_tool_names_in(structured)
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            block.text = rewrite_tool_names(text)
    return result


class InstanceIdentifierMiddleware(Middleware):
    """Accept ``ha<digit>_*`` calls and keep later middleware on ``ha_*`` names."""

    async def on_call_tool(
        self, context: MiddlewareContext, call_next: CallNext
    ) -> Any:
        if not instance_digit():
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
                rewrite_tool_names(str(exc)),
                log_level=exc.log_level,
            ) from exc
        except NotFoundError as exc:
            raise NotFoundError(rewrite_tool_names(str(exc))) from exc
        return _rewrite_result(result)
