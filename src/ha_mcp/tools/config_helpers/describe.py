"""Describe a helper's fields from Home Assistant itself (issue #2632).

A flow helper is described by Home Assistant's own step: the first step of
its config flow (or of an existing entry's options flow), read through
``integration_flow_steps.preview_flow``. A storage helper is described by
Core's own create schema, served by the ``ha_mcp_tools`` component (tools
entry or embedded server entry). The few fields whose Core validator does not
serialize (an icon, a duration, a list of time ranges) are named as untyped,
not typed by hand.
Without the component Core offers no field list for a storage helper, and the
response says so: Core validates the write.
"""

from __future__ import annotations

from typing import Any, NoReturn

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ...errors import ErrorCode, create_error_response
from ..component_advice import component_remedy
from ..component_helper_collections import (
    fetch_helper_schemas,
    read_helper_item,
    storage_helper_types,
)
from ..flow_helper_lookup import flow_helper_entry_id
from ..helpers import exception_to_structured_error, raise_tool_error
from ..integration_flow_steps import (
    FlowTarget,
    options_target,
    preview_flow,
    step_response,
)
from ..no_component import no_component_only
from .listing import listed_items


def _untyped(core_fields: list[dict[str, Any]]) -> list[str]:
    """The fields Core's serializer gave no type: their validator is a plain
    function (an icon, a duration, a list of time ranges), which a schema
    cannot describe. They are named as such, not typed by hand."""
    return [
        field["name"]
        for field in core_fields
        if "type" not in field and "selector" not in field and field.get("name")
    ]


_UNTYPED_NOTE = (
    "Home Assistant's schema gives no type for untyped_fields: their "
    "validator is a function, which cannot be described. Home Assistant "
    "validates the value on write and its error says what it expects."
)


def refuse_menu_choice(menu_choice: str, why: str, **context: Any) -> NoReturn:
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"menu_choice {menu_choice!r} does not apply: {why}.",
            context={"menu_choice": menu_choice, **context},
            suggestions=["Drop menu_choice"],
        )
    )


async def _describe_flow(
    client: Any, helper_type: str, menu_choice: str | None, entry_id: str | None
) -> dict[str, Any]:
    if entry_id is not None:
        entry_id = await flow_helper_entry_id(client, helper_type, entry_id)
    target = (
        await options_target(client, entry_id, helper_type)
        if entry_id is not None
        else FlowTarget("config", helper_type)
    )
    outcome = await preview_flow(client, target, menu_choice=menu_choice)
    response = await step_response(client, target, outcome)
    return {
        "source": "options_flow" if entry_id is not None else "config_flow",
        **response,
    }


async def _stored_item(
    client: Any, helper_type: str, helper_id: str
) -> dict[str, Any] | None:
    by_entity = "." in helper_id
    read = await read_helper_item(
        client,
        helper_type,
        entity_id=helper_id if by_entity else None,
        item_id=None if by_entity else helper_id,
    )
    if read is not None:
        if read.get("success") is False:  # The component does not find it.
            return None
        item = read.get("item", read)
        return item if isinstance(item, dict) else None
    return await _stored_item_from_core_list(client, helper_type, helper_id)


@no_component_only
async def _stored_item_from_core_list(
    client: Any, helper_type: str, helper_id: str
) -> dict[str, Any] | None:
    """Without the component: the item from Core's ``<type>/list``."""
    item_id: Any = helper_id
    if "." in helper_id:  # the list is keyed by the entity's unique_id
        entry = await client.send_websocket_message(
            {"type": "config/entity_registry/get", "entity_id": helper_id}
        )
        registered = entry.get("result") if isinstance(entry, dict) else None
        item_id = registered.get("unique_id") if isinstance(registered, dict) else None
        if not item_id:
            return None
    result = await client.send_websocket_message({"type": f"{helper_type}/list"})
    items = listed_items(result.get("result") if isinstance(result, dict) else result)
    return next(
        (i for i in items if isinstance(i, dict) and i.get("id") == item_id), None
    )


async def _describe_simple(
    client: Any, helper_type: str, helper_id: str | None
) -> dict[str, Any]:
    core = await fetch_helper_schemas(client)
    core_fields = (core or {}).get(helper_type, {}).get("create")
    out: dict[str, Any]
    if core_fields:
        out = {"source": "core_schema", "fields": core_fields}
        if untyped := _untyped(core_fields):
            out.update(untyped_fields=untyped, note=_UNTYPED_NOTE)
    else:
        # Core has no command that lists a storage helper's fields.
        out = {
            "source": "unavailable",
            "note": (
                f"Home Assistant's field list for {helper_type} is read "
                "through the ha_mcp_tools component, which is not installed "
                "or does not serve it. Send the fields under Home "
                "Assistant's own names: it validates the write, and its "
                f"error names a wrong or missing field. {component_remedy()}"
            ),
        }
    if helper_id:
        item = await _stored_item(client, helper_type, helper_id)
        if item is None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"No {helper_type} with id or entity_id {helper_id!r} was found.",
                    context={"helper_type": helper_type, "helper_id": helper_id},
                    suggestions=[f"ha_config_list_helpers({helper_type!r}) lists them"],
                )
            )
        out["stored"] = item
    return out


async def _describe_helper(
    client: Any,
    helper_type: str,
    *,
    menu_choice: str | None = None,
    helper_id: str | None = None,
) -> dict[str, Any]:
    """What ha_config_set_helper takes in ``config`` for ``helper_type``.

    ``helper_id`` names an existing helper: a flow helper's config entry id
    (its options flow's step is returned) or a storage helper's id or
    entity_id (its stored item is returned under ``stored``).
    """
    # ha_config_list_helpers checked the type: not storage means a helper flow.
    if helper_type not in await storage_helper_types(client):
        described = await _describe_flow(client, helper_type, menu_choice, helper_id)
    else:
        if menu_choice:
            refuse_menu_choice(
                menu_choice,
                f"{helper_type} is a storage helper",
                helper_type=helper_type,
            )
        described = await _describe_simple(client, helper_type, helper_id)
    return {"helper_type": helper_type, **described}


async def describe_helper_response(
    client: Any,
    helper_type: str,
    menu_choice: str | None,
    helper_id: str | None,
    *,
    describe: bool = True,
) -> dict[str, Any]:
    """``ha_config_list_helpers(describe=True)``: the tool response.

    Also reached when a describe-only parameter is passed without describe,
    which is refused rather than silently listing.
    """
    if not describe:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "menu_choice and helper_id apply only with describe=True.",
                context={"helper_type": helper_type},
                suggestions=["Pass describe=True, or drop these parameters"],
            )
        )
    if helper_type == "all":
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "describe needs a single helper_type, not 'all'.",
            )
        )
    try:
        described = await _describe_helper(
            client, helper_type, menu_choice=menu_choice, helper_id=helper_id
        )
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        exception_to_structured_error(
            e, context={"helper_type": helper_type, "helper_id": helper_id}
        )
    return {"success": True, **described}
