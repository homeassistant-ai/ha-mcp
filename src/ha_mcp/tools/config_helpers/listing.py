"""Helper listing for ha_config_list_helpers, from Home Assistant's own answers.

A storage helper is an item of Core's ``<type>/list`` and a flow helper a row of
Core's config entries, each passed on whole. The ``ha_mcp_tools`` component adds
beside them what Core's answer does not carry: the entity-registry rows, and a
flow helper's ``options``.
"""

from typing import Any, NoReturn

from ...errors import ErrorCode, create_error_response
from ..component_advice import COMPONENT_INSTALL_HINT
from ..component_api import UNKNOWN_COMMAND_CODE, ask_component
from ..component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from ..helper_flows import core_helper_domains, storage_helper_types
from ..helpers import raise_core_refusal, raise_tool_error
from ..response_helpers import build_pagination_metadata

# HA-MCP's helper tools also manage these; Core files them as a system and an
# entity integration, not as helpers.
_MANAGED_STORAGE_TYPES = frozenset({"person", "tag", "zone"})

# options_withheld on a custom helper integration's entry: nothing tells which
# of its options hold credentials.
_OPTIONS_WITHHELD_CUSTOM = "custom_integration"

_REGISTRY_ROWS_NEED_COMPONENT = (
    "The helpers carry no entity-registry row ('entity'): the ha_mcp_tools "
    "component adds it and did not answer. " + COMPONENT_INSTALL_HINT
)


def listed_items(listed: Any) -> list[Any]:
    """The editable items of a ``<type>/list`` result.

    person/list nests them under "storage" (its "config" persons come from
    YAML); every other storage collection returns the list itself.
    """
    if isinstance(listed, dict):
        listed = listed.get("storage")
    return listed if isinstance(listed, list) else []


async def _core_list(
    client: Any, helper_type: str, *, unknown_is_empty: bool = False
) -> list[dict[str, Any]] | None:
    """Core's ``<helper_type>/list``, one record per item.

    person/list groups its items (``{"storage": [...], "config": [...]}``); each
    item then carries its group as ``source``, so the listing pages as one list.
    ``None`` when Core has no such command and ``unknown_is_empty`` is set.
    """
    reply = await client.send_websocket_message(
        {"type": f"{helper_type}/list"},
        expected_error_codes=frozenset({UNKNOWN_COMMAND_CODE})
        if unknown_is_empty
        else frozenset(),
    )
    if not reply.get("success"):
        if unknown_is_empty and reply.get("error_code") == UNKNOWN_COMMAND_CODE:
            return None
        raise_core_refusal(f"{helper_type}/list", reply, {"helper_type": helper_type})
    answer = reply.get("result")
    if isinstance(answer, dict):
        return [
            {**item, "source": group}
            for group, items in answer.items()
            for item in items
        ]
    return list(answer or [])


async def storage_helper_records(
    client: Any, helper_type: str, *, unknown_is_empty: bool = False
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """A storage type's items, each with its entity-registry row beside as
    ``entity`` (``None`` when the registry holds none), and the warnings.

    The row is the one Core's collection keys by the item's id
    (``async_get_entity_id(type, type, id)``). Without the component the items
    go out as Core sent them, with a warning.
    """
    items = await _core_list(client, helper_type, unknown_is_empty=unknown_is_empty)
    if not items:
        return items, []
    found = await ask_component(
        client,
        "registry_lookup",
        unique_ids=[str(item["id"]) for item in items],
        domain=helper_type,
        platform=helper_type,
    )
    if found is None:
        return items, [_REGISTRY_ROWS_NEED_COMPONENT]
    rows = {row["unique_id"]: row for row in found["entities"]}
    return [{**item, "entity": rows.get(str(item["id"]))} for item in items], []


async def flow_helper_records(
    client: Any, helper_type: str | None
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """The helper config entries (of ``helper_type``, or all), and the warnings.

    Each is Core's config-entry row as ``config_entries/get`` sends it, with the
    component's ``options`` beside (``options_withheld`` in their place for a
    custom helper integration) and ``entities``, the entity-registry rows of
    the entry. ``None`` when no component answers.
    """
    read = await fetch_config_entries(
        client, domain=helper_type, integration_type="helper"
    )
    if read is None:
        return None
    entities: dict[str, list[dict[str, Any]]] = {}
    if read.rows:
        found = await ask_component(
            client,
            "registry_lookup",
            config_entry_ids=[row["entry_id"] for row in read.rows],
        )
        for row in (found or {}).get("entities", []):
            entities.setdefault(row["config_entry_id"], []).append(row)
    core_domains = await core_helper_domains(client)
    records = []
    for row in read.rows:
        record = {**row, "entities": entities.get(row["entry_id"], [])}
        if row["domain"] not in core_domains:
            record.pop("options", None)
            record["options_withheld"] = _OPTIONS_WITHHELD_CUSTOM
        records.append(record)
    return records, [SCRUB_DEGRADED_WARNING] if read.secret_scrub_degraded else []


async def all_helper_records(client: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Every helper, each record with its ``helper_type`` beside.

    The storage types are Core's helper integrations without a config flow that
    answer a ``<type>/list``, and the managed ones; the flow helpers are Core's
    config entries of helper integrations. Requires the component.
    """
    flows = await flow_helper_records(client, None)
    if flows is None:
        _raise_all_requires_component()
    helpers: list[dict[str, Any]] = []
    warnings: list[str] = list(flows[1])
    for helper_type in sorted(
        await storage_helper_types(client) | _MANAGED_STORAGE_TYPES
    ):
        records, type_warnings = await storage_helper_records(
            client, helper_type, unknown_is_empty=True
        )
        helpers.extend({**r, "helper_type": helper_type} for r in records or [])
        warnings.extend(w for w in type_warnings if w not in warnings)
    helpers.extend({**r, "helper_type": r["domain"]} for r in flows[0])
    return helpers, warnings


def helpers_response(
    helper_type: str, helpers: list[dict[str, Any]], warnings: list[str]
) -> dict[str, Any]:
    """The listing envelope, before :func:`_paginate_helpers_response`."""
    label = "" if helper_type == "all" else f"{helper_type} "
    response: dict[str, Any] = {
        "success": True,
        "helper_type": helper_type,
        "count": len(helpers),
        "helpers": helpers,
        "message": f"Found {len(helpers)} {label}helper(s)",
    }
    if warnings:
        response["warnings"] = warnings
    return response


def _paginate_helpers_response(
    response: dict[str, Any], offset: int, limit: int
) -> dict[str, Any]:
    """Slice a helper listing envelope down to one page.

    ``count`` becomes the page size and ``total_count`` carries the full size,
    matching ``ha_list_services``.
    """
    helpers: list[Any] = response["helpers"]
    total_count = len(helpers)
    page = helpers[offset : offset + limit]
    return {
        **response,
        "helpers": page,
        **build_pagination_metadata(total_count, offset, limit, len(page)),
    }


def _raise_flow_requires_component(helper_type: str) -> NoReturn:
    """Raise the structured error for a flow helper when no component answers.

    A flow helper's options come only from the ha_mcp_tools component, so
    without it the listing is an error, never a silent empty list.
    """
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_NOT_INSTALLED,
            f"Listing '{helper_type}' (a flow-based helper) requires the "
            "ha_mcp_tools custom component (>= 1.1.0); the built-in listing "
            "path cannot enumerate flow helpers.",
            context={"helper_type": helper_type},
        )
    )


def _raise_all_requires_component() -> NoReturn:
    """Raise the structured error for an all-types listing when no component
    answers: it includes the flow helpers, so it needs the component like them.
    """
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_NOT_INSTALLED,
            "Listing all helper types in one call (helper_type='all') requires "
            "the ha_mcp_tools custom component (>= 1.1.0); without it, list a "
            "specific helper_type instead.",
            context={"helper_type": "all"},
        )
    )
