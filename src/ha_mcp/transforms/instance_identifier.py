"""Expose instance-prefixed tool names without changing registered names."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ha_mcp._vendor.fastmcp.server.transforms import Transform
from ha_mcp._vendor.fastmcp.tools.base import Tool

from ..instance_identifier import (
    canonical_tool_name,
    expose_tool_name,
    instance_digit,
    rewrite_tool_names,
)

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp.server.transforms import GetToolNext
    from ha_mcp._vendor.fastmcp.utilities.versions import VersionSpec


def expose_tool(tool: Tool) -> Tool:
    """Return ``tool`` with its exposed name and rewritten description."""
    if not instance_digit():
        return tool
    update: dict[str, str] = {"name": expose_tool_name(tool.name)}
    if tool.description:
        update["description"] = rewrite_tool_names(tool.description)
    if tool.title:
        update["title"] = rewrite_tool_names(tool.title)
    return tool.model_copy(update=update)


class InstanceIdentifierTransform(Transform):
    """Advertise ``ha<digit>_*`` names while lookup still accepts both forms."""

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        if not instance_digit():
            return tools
        return [expose_tool(tool) for tool in tools]

    async def get_tool(
        self,
        name: str,
        call_next: GetToolNext,
        *,
        version: VersionSpec | None = None,
    ) -> Tool | None:
        tool = await call_next(canonical_tool_name(name), version=version)
        if tool is None and canonical_tool_name(name) != name:
            tool = await call_next(name, version=version)
        return expose_tool(tool) if tool is not None else None


def install_instance_identifier(mcp: object) -> None:
    """Register the catalog transform after search has wrapped the tools."""
    mcp.add_transform(InstanceIdentifierTransform())  # type: ignore[attr-defined]
