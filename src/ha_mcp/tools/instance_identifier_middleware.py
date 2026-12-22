"""Map instance-prefixed tool calls onto the canonical ``ha_*`` names."""

from __future__ import annotations

from typing import Any

from ha_mcp._vendor.fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)

from ..instance_identifier import (
    canonical_tool_name,
    configured_instance_identifier,
    use_instance_identifier,
)
from ..tool_dispatch import CALL_PROXY_META_TOOLS


def _canonicalize_proxy_envelope(arguments: dict[str, Any]) -> dict[str, Any]:
    """Map a proxy ``name``, including a nested proxy envelope, to ``ha_*``."""
    name = arguments.get("name")
    if not isinstance(name, str):
        return arguments
    target = canonical_tool_name(name)
    updated = arguments if target == name else {**arguments, "name": target}
    if target not in CALL_PROXY_META_TOOLS:
        return updated
    nested = updated.get("arguments")
    if not isinstance(nested, dict):
        return updated
    nested_updated = _canonicalize_proxy_envelope(nested)
    if nested_updated is nested:
        return updated
    return {**updated, "arguments": nested_updated}


def _canonicalize_arguments(tool_name: str, arguments: Any) -> Any:
    """Map the ``name`` argument of a call proxy. Other arguments stay as sent."""
    if tool_name not in CALL_PROXY_META_TOOLS or not isinstance(arguments, dict):
        return arguments
    return _canonicalize_proxy_envelope(arguments)


class InstanceIdentifierMiddleware(Middleware):
    """Accept ``ha<digit>_*`` calls and keep later middleware on ``ha_*`` names.

    Results and errors pass through unchanged. Only the called tool name and
    a call proxy's ``name`` argument are mapped.
    """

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
            return await call_next(context)
