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
from pydantic import TypeAdapter, ValidationError

from ._tool_param_tables import DICT_TOOLS, OPERATIONS_TOOLS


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
        register_fn(mcp, MagicMock(), device_tools=MagicMock())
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


@pytest.mark.parametrize(
    ("module", "register_fn", "tool_name", "param_name"),
    OPERATIONS_TOOLS,
)
def test_list_param_does_not_advertise_string(
    module, register_fn, tool_name, param_name
):
    """List parameter schema must not include type:string."""
    import importlib

    mod = importlib.import_module(module)
    fn = getattr(mod, register_fn)
    schema = _get_param_schema(fn, tool_name, param_name)
    assert not _contains_string_type(schema), (
        f"{tool_name}.{param_name}: schema still advertises string type. Schema: {schema}"
    )


@pytest.mark.parametrize(
    ("module", "register_fn", "tool_name", "param_name"),
    OPERATIONS_TOOLS,
)
def test_list_param_advertises_array(module, register_fn, tool_name, param_name):
    """List parameter schema must include type:array."""
    import importlib

    mod = importlib.import_module(module)
    fn = getattr(mod, register_fn)
    schema = _get_param_schema(fn, tool_name, param_name)
    has_array = schema.get("type") == "array" or any(
        v.get("type") == "array" for v in schema.get("anyOf", [])
    )
    assert has_array, (
        f"{tool_name}.{param_name}: schema does not include type:array. Schema: {schema}"
    )


def test_bulk_operations_schema_names_required_item_fields():
    """Models must see the bulk item contract instead of an untyped object."""
    from ha_mcp.tools.tools_service import register_service_tools

    parameters = _get_tool_parameters(register_service_tools, "ha_call_service")
    operations = parameters["properties"]["operations"]
    # ``operations`` is optional, so the array branch sits in an ``anyOf``.
    array = next(
        branch
        for branch in operations.get("anyOf", [operations])
        if branch.get("type") == "array"
    )
    item_schema = array["items"]
    if "$ref" in item_schema:
        item_schema = parameters["$defs"][item_schema["$ref"].rsplit("/", 1)[-1]]

    assert item_schema["type"] == "object"
    assert set(item_schema["required"]) == {"domain", "service"}
    assert {"domain", "service", "entity_id", "target", "data"} <= set(
        item_schema["properties"]
    )
    assert item_schema["additionalProperties"] is False
    assert item_schema["properties"]["domain"]["minLength"] == 1
    assert item_schema["properties"]["service"]["minLength"] == 1
    assert item_schema["properties"]["entity_id"]["minLength"] == 1
    for removed in ("action", "parameters", "timeout_seconds", "validate_first"):
        assert removed not in item_schema["properties"]
    assert (
        "Each row takes domain, service and optional entity_id"
        in operations["description"]
    )


@pytest.mark.parametrize(
    "obsolete_key",
    ["action", "parameters", "timeout_seconds", "validate_first"],
)
def test_bulk_operation_schema_rejects_obsolete_keys(
    obsolete_key: str,
):
    """The advertised item contract rejects obsolete legacy row keys."""
    from ha_mcp.tools.tools_service import BulkControlOperation

    operation = {
        "domain": "light",
        "service": "turn_off",
        "entity_id": "light.kitchen",
        obsolete_key: "off",
    }

    with pytest.raises(ValidationError):
        TypeAdapter(BulkControlOperation).validate_python(operation)


def test_bulk_operation_data_coerces_json_object_string():
    """Nested data retains the project's lenient JSON-string compatibility."""
    from ha_mcp.tools.tools_service import BulkControlOperation

    operation = TypeAdapter(BulkControlOperation).validate_python(
        {
            "domain": "light",
            "service": "turn_on",
            "entity_id": "light.kitchen",
            "data": '{"brightness_pct": 30}',
        }
    )

    assert operation["data"] == {"brightness_pct": 30}


def test_bulk_operation_target_coerces_json_object_string():
    """Nested target retains the project's lenient JSON-string compatibility."""
    from ha_mcp.tools.tools_service import BulkControlOperation

    operation = TypeAdapter(BulkControlOperation).validate_python(
        {
            "domain": "light",
            "service": "turn_on",
            "target": '{"area_id": "kitchen"}',
        }
    )

    assert operation["target"] == {"area_id": "kitchen"}


def test_bulk_operation_requires_non_empty_domain_and_service():
    """The row refuses an empty domain or service."""
    from ha_mcp.tools.tools_service import BulkControlOperation

    adapter = TypeAdapter(BulkControlOperation)
    operation = {"domain": "light", "service": "turn_off"}

    for bad in (
        {"service": "turn_off"},
        {"domain": "light"},
        {**operation, "domain": ""},
        {**operation, "service": ""},
    ):
        with pytest.raises(ValidationError):
            adapter.validate_python(bad)

    assert adapter.validate_python(operation) == operation


def test_bulk_operation_data_must_be_an_object():
    """Only a JSON object (or its string spelling) satisfies the data field."""
    from ha_mcp.tools.tools_service import BulkControlOperation

    adapter = TypeAdapter(BulkControlOperation)
    operation = {"domain": "light", "service": "turn_off"}

    for invalid_value in (None, 123, "null", "[1, 2]", "{not-json"):
        with pytest.raises(ValidationError):
            adapter.validate_python({**operation, "data": invalid_value})

    assert adapter.validate_python({**operation, "data": {}}) == {
        **operation,
        "data": {},
    }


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
