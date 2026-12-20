"""Expose instance-prefixed tool names without changing registered names."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ha_mcp._vendor.fastmcp.server.transforms import Transform
from ha_mcp._vendor.fastmcp.tools.base import Tool

from ..instance_identifier import (
    canonical_tool_name,
    configured_instance_identifier,
    expose_tool_name,
    register_tool_names,
    rewrite_tool_names,
    use_instance_identifier,
)

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp.server.transforms import GetToolNext
    from ha_mcp._vendor.fastmcp.utilities.versions import VersionSpec


def expose_tool(tool: Tool) -> Tool:
    """Return ``tool`` with its exposed name and rewritten description."""
    from ..instance_identifier import instance_digit

    if not instance_digit():
        return tool
    update: dict[str, str] = {"name": expose_tool_name(tool.name)}
    if tool.description:
        update["description"] = rewrite_tool_names(tool.description)
    if tool.title:
        update["title"] = rewrite_tool_names(tool.title)
    return tool.model_copy(update=update)


def _registered_tool_names(mcp: object) -> list[str]:
    provider = getattr(mcp, "local_provider", None)
    components = getattr(provider, "_components", {})
    names: list[str] = []
    for component in components.values():
        name = getattr(component, "name", None)
        if isinstance(name, str):
            names.append(name)
    return names


class InstanceIdentifierTransform(Transform):
    """Advertise ``ha<digit>_*`` names while lookup still accepts both forms."""

    def __init__(self, digit: str | None = None) -> None:
        self.digit = configured_instance_identifier() if digit is None else digit

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        with use_instance_identifier(self.digit):
            if not self.digit:
                return tools
            return [expose_tool(tool) for tool in tools]

    async def get_tool(
        self,
        name: str,
        call_next: GetToolNext,
        *,
        version: VersionSpec | None = None,
    ) -> Tool | None:
        with use_instance_identifier(self.digit):
            tool = await call_next(canonical_tool_name(name), version=version)
            if tool is None and canonical_tool_name(name) != name:
                tool = await call_next(name, version=version)
            return expose_tool(tool) if tool is not None else None


def install_instance_identifier(mcp: object) -> None:
    """Register the catalog transform after search has wrapped the tools."""
    register_tool_names(_registered_tool_names(mcp))
    mcp.add_transform(InstanceIdentifierTransform())  # type: ignore[attr-defined]
