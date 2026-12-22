"""Expose instance-prefixed tool names without changing registered names.

``Namespace`` is the vendored prefix transform. Its stock mapping is
``prefix_name``, it renames resources and prompts, and it looks a tool up
only under the prefixed name. This subclass keeps that tool-list hook and
replaces the mapping with ``ha_<name>`` <-> ``ha<digit>_<name>``. Resource
URIs, including ``skill://``, and prompts stay as registered. Lookup
accepts both the exposed name and the canonical name, so a client holding
an older catalog can still call the tool.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from ha_mcp._vendor.fastmcp.server.transforms import Transform
from ha_mcp._vendor.fastmcp.server.transforms.namespace import Namespace

from ..instance_identifier import (
    canonical_tool_name,
    configured_instance_identifier,
    expose_tool_name,
    use_instance_identifier,
)

if TYPE_CHECKING:
    from ha_mcp._vendor.fastmcp.prompts.base import Prompt
    from ha_mcp._vendor.fastmcp.resources.base import Resource
    from ha_mcp._vendor.fastmcp.resources.template import ResourceTemplate
    from ha_mcp._vendor.fastmcp.server.transforms import (
        GetPromptNext,
        GetResourceNext,
        GetResourceTemplateNext,
        GetToolNext,
    )
    from ha_mcp._vendor.fastmcp.tools.base import Tool
    from ha_mcp._vendor.fastmcp.utilities.versions import VersionSpec


class InstanceIdentifierTransform(Namespace):
    """Advertise ``ha<digit>_*`` tool names. Descriptions and titles stay as registered."""

    def __init__(self, digit: str | None = None) -> None:
        self.digit = configured_instance_identifier() if digit is None else digit
        # Namespace requires a prefix. Tool naming below does not use it:
        # ``ha_get_state`` becomes ``ha7_get_state``, not ``7_ha_get_state``.
        super().__init__(self.digit)

    def __repr__(self) -> str:
        return f"InstanceIdentifierTransform({self.digit!r})"

    def _transform_name(self, name: str) -> str:
        with use_instance_identifier(self.digit):
            return expose_tool_name(name)

    def _reverse_name(self, name: str) -> str | None:
        with use_instance_identifier(self.digit):
            canonical = canonical_tool_name(name)
        if canonical != name or name.startswith("ha_"):
            return canonical
        return None

    async def list_tools(self, tools: Sequence[Tool]) -> Sequence[Tool]:
        if not self.digit:
            return tools
        return [
            tool.model_copy(update={"name": self._transform_name(tool.name)})
            for tool in tools
        ]

    async def get_tool(
        self,
        name: str,
        call_next: GetToolNext,
        *,
        version: VersionSpec | None = None,
    ) -> Tool | None:
        if not self.digit:
            return await call_next(name, version=version)
        with use_instance_identifier(self.digit):
            canonical = canonical_tool_name(name)
        tool = await call_next(canonical, version=version)
        if tool is None and canonical != name:
            tool = await call_next(name, version=version)
        if tool is None:
            return None
        return tool.model_copy(update={"name": self._transform_name(tool.name)})

    # Stock Namespace rewrites resource URIs, templates, and prompts. Skill
    # resources are addressed as skill://..., and prompts are not tools, so
    # those listings stay exactly as registered.
    async def list_resources(self, resources: Sequence[Resource]) -> Sequence[Resource]:
        return await Transform.list_resources(self, resources)

    async def get_resource(
        self,
        uri: str,
        call_next: GetResourceNext,
        *,
        version: VersionSpec | None = None,
    ) -> Resource | None:
        return await Transform.get_resource(self, uri, call_next, version=version)

    async def list_resource_templates(
        self, templates: Sequence[ResourceTemplate]
    ) -> Sequence[ResourceTemplate]:
        return await Transform.list_resource_templates(self, templates)

    async def get_resource_template(
        self,
        uri: str,
        call_next: GetResourceTemplateNext,
        *,
        version: VersionSpec | None = None,
    ) -> ResourceTemplate | None:
        return await Transform.get_resource_template(
            self, uri, call_next, version=version
        )

    async def list_prompts(self, prompts: Sequence[Prompt]) -> Sequence[Prompt]:
        return await Transform.list_prompts(self, prompts)

    async def get_prompt(
        self, name: str, call_next: GetPromptNext, *, version: VersionSpec | None = None
    ) -> Prompt | None:
        return await Transform.get_prompt(self, name, call_next, version=version)


def install_instance_identifier(mcp: object) -> None:
    """Register the catalog transform after search has wrapped the tools."""
    mcp.add_transform(InstanceIdentifierTransform())  # type: ignore[attr-defined]
