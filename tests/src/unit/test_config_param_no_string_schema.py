"""Schema regression test: dict/object parameters must not advertise string type.

Verifies that the MCP JSON schema for parameters that must be dicts/objects
never includes type:string or an anyOf containing string. A string in the schema
tells models that passing a JSON string is valid, causing retry loops when models
pass strings that fail server-side parsing.

Fix: annotate as `dict | None`, not `str | dict | None`.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from ._tool_param_tables import DICT_TOOLS


def _get_param_schema(
    register_fn: Callable[..., Any], tool_name: str, param_name: str
) -> dict[str, Any]:
    """Return one parameter schema from a freshly registered MCP tool."""
    return _get_tool_parameters(register_fn, tool_name)["properties"][param_name]


def _get_tool_parameters(
    register_fn: Callable[..., Any], tool_name: str
) -> dict[str, Any]:
    """Return the complete JSON schema for a freshly registered MCP tool."""
    from ha_mcp._vendor.fastmcp import FastMCP

    async def _inner() -> dict[str, Any]:
        """Register the tool and retrieve its complete schema asynchronously."""
        mcp = FastMCP("test")
        register_fn(mcp, MagicMock())
        tool = await mcp.get_tool(tool_name)
        return tool.parameters

    return asyncio.run(_inner())


def _contains_string_type(schema: dict[str, Any]) -> bool:
    """Return True if the schema allows string values."""
    return schema.get("type") == "string" or any(
        variant.get("type") == "string" for variant in schema.get("anyOf", [])
    )


@pytest.mark.parametrize(
    ("module", "register_fn", "tool_name", "param_name"),
    DICT_TOOLS,
)
def test_param_does_not_advertise_string(module, register_fn, tool_name, param_name):
    """Object/dict parameter schema must not include type:string."""
    import importlib

    mod = importlib.import_module(module)
    fn = getattr(mod, register_fn)
    schema = _get_param_schema(fn, tool_name, param_name)
    assert not _contains_string_type(schema), (
        f"{tool_name}.{param_name}: schema still advertises string type. Schema: {schema}"
    )


@pytest.mark.parametrize(
    ("module", "register_fn", "tool_name", "param_name"),
    DICT_TOOLS,
)
def test_param_advertises_object(module, register_fn, tool_name, param_name):
    """Object/dict parameter schema must include type:object."""
    import importlib

    mod = importlib.import_module(module)
    fn = getattr(mod, register_fn)
    schema = _get_param_schema(fn, tool_name, param_name)
    has_object = schema.get("type") == "object" or any(
        v.get("type") == "object" for v in schema.get("anyOf", [])
    )
    assert has_object, (
        f"{tool_name}.{param_name}: schema does not include type:object. Schema: {schema}"
    )


def test_ha_call_service_params_all_have_descriptions():
    """Every ha_call_service schema property carries a non-empty description.

    Regression guard for PR #2327 / issue #2324: a bare Annotated[..., None]
    (no Field(description=...)) silently drops the property's schema
    description, so this would not catch a docstring lying about behavior —
    only a param that goes fully undocumented again.
    """
    from ha_mcp.tools.tools_service import register_service_tools

    properties = _get_tool_parameters(register_service_tools, "ha_call_service")[
        "properties"
    ]

    undocumented = [
        name
        for name, schema in properties.items()
        if not schema.get("description", "").strip()
    ]
    assert not undocumented, (
        f"ha_call_service params missing a schema description: {undocumented}"
    )
