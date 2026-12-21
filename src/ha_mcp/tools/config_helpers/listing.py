"""Helper listing for ha_config_list_helpers, from Home Assistant's own answers.

A storage helper is an item of Core's ``<type>/list``, passed on whole (a
person item adds its group as ``source``). A flow helper is a row of the
component's ``config_entries``: Core's ``config_entries/get`` row plus the
entry's ``options``, ``unique_id`` and ``subentries``. Beside each, the
``ha_mcp_tools`` component adds the entity-registry rows Core's answer does not
carry.
"""

from typing import Any, NoReturn

from ...client.exceptions import HomeAssistantCommandError
from ...errors import ErrorCode, create_error_response
from ..component_advice import install_hint_if_absent
from ..component_api import UNKNOWN_COMMAND_CODE, ask_component, is_unknown_command
from ..component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from ..helper_flows import core_helper_domains, storage_helper_types
from ..helpers import exception_to_structured_error, raise_tool_error
from ..response_helpers import build_pagination_metadata
from .schemas import SIMPLE_HELPER_TYPES

# HA-MCP's helper tools also manage these; Core does not file them as helpers.
_MANAGED_STORAGE_TYPES = frozenset({"person", "tag", "zone"})

# options_withheld on a custom helper integration's entry: nothing tells which
# of its options hold credentials.
_OPTIONS_WITHHELD_CUSTOM = "custom_integration"

_ROWS_UNANSWERED = (
    "The helpers carry no entity-registry rows ('{key}'): the ha_mcp_tools "
    "component adds them and did not answer (absent, outdated or failed)."
)

_TYPES_NOT_SET_UP = (
    "Not listed: {types}. Home Assistant answered unknown_command to their "
    "<type>/list, so it has not set them up; its log says why."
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
    try:
        answer = await client.run_ws_command(
            {"type": f"{helper_type}/list"},
            expected_error_codes=frozenset({UNKNOWN_COMMAND_CODE})
            if unknown_is_empty
            else frozenset(),
        )
    except HomeAssistantCommandError as err:
        if unknown_is_empty and is_unknown_command(err):
            return None
        exception_to_structured_error(err, context={"helper_type": helper_type})
    if isinstance(answer, dict):
        return [
            {**item, "source": group}
            for group, items in answer.items()
            for item in items
        ]
    return list(answer or [])


async def _storage_helper_records(
    client: Any, helper_type: str, *, unknown_is_empty: bool = False
) -> tuple[list[dict[str, Any]] | None, list[str]]:
    """A storage type's items, each with its entity-registry row beside as
    ``entity`` (``None`` when the registry holds none), and the warnings.

    The row is the one Core's collection keys by the item's id
    (``async_get_entity_id(type, type, id)``). When the component does not
    answer, the items go out as Core sent them, with a warning. The items are
    ``None`` when Core answers ``unknown_command`` and ``unknown_is_empty`` is
    set, as in :func:`_core_list`.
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
        return items, [_rows_unanswered(client, "entity")]
    rows = {row["unique_id"]: row for row in found["entities"]}
    return [{**item, "entity": rows.get(str(item["id"]))} for item in items], []


async def _flow_helper_records(
    client: Any, helper_type: str | None
) -> tuple[list[dict[str, Any]], list[str]] | None:
    """The helper config entries (of ``helper_type``, or all), and the warnings.

    Each is the component's config-entry row (``options_withheld`` in place of
    a custom helper integration's ``options``) with ``entities`` beside, the
    entity-registry rows of the entry; without an answer to that read the
    records leave ``entities`` out and a warning says so. ``None`` when no
    component answers.
    """
    read = await fetch_config_entries(
        client, domain=helper_type, integration_type="helper"
    )
    if read is None:
        return None
    warnings = [SCRUB_DEGRADED_WARNING] if read.secret_scrub_degraded else []
    if not read.rows:
        return [], warnings
    found = await ask_component(
        client,
        "registry_lookup",
        config_entry_ids=[row["entry_id"] for row in read.rows],
    )
    entities: dict[str, list[dict[str, Any]]] = {}
    if found is None:
        warnings.append(_rows_unanswered(client, "entities"))
    else:
        for row in found["entities"]:
            entities.setdefault(row["config_entry_id"], []).append(row)
    core_domains = await core_helper_domains(client)
    records = []
    for row in read.rows:
        record = dict(row)
        if found is not None:
            record["entities"] = entities.get(row["entry_id"], [])
        if row["domain"] not in core_domains:
            record.pop("options", None)
            record["options_withheld"] = _OPTIONS_WITHHELD_CUSTOM
        records.append(record)
    return records, warnings


async def _all_helper_records(client: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Every helper, each record with its ``helper_type`` beside.

    The storage types are Core's helper integrations without a config flow that
    answer a ``<type>/list``, and the managed ones; the flow helpers are Core's
    config entries of helper integrations. Requires the component.
    """
    flows = await _flow_helper_records(client, None)
    if flows is None:
        _raise_all_requires_component()
    flow_helpers, warnings = flows
    helpers: list[dict[str, Any]] = []
    not_set_up: list[str] = []
    for helper_type in sorted(
        await storage_helper_types(client) | _MANAGED_STORAGE_TYPES
    ):
        records, type_warnings = await _storage_helper_records(
            client, helper_type, unknown_is_empty=True
        )
        if records is None:
            # A type HA-MCP manages has a <type>/list once set up; Core
            # describes others (manual) that never have one.
            if helper_type in SIMPLE_HELPER_TYPES:
                not_set_up.append(helper_type)
            continue
        helpers.extend({**r, "helper_type": helper_type} for r in records)
        warnings.extend(w for w in type_warnings if w not in warnings)
    if not_set_up:
        warnings.append(_TYPES_NOT_SET_UP.format(types=", ".join(not_set_up)))
    helpers.extend({**r, "helper_type": r["domain"]} for r in flow_helpers)
    return helpers, warnings


async def helper_records(
    client: Any, helper_type: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """The records of a storage type, a flow type or "all", and the warnings."""
    if helper_type == "all":
        return await _all_helper_records(client)
    if helper_type in SIMPLE_HELPER_TYPES:
        records, warnings = await _storage_helper_records(client, helper_type)
        return records or [], warnings
    flows = await _flow_helper_records(client, helper_type)
    if flows is None:
        _raise_flow_requires_component(helper_type)
    return flows


def helpers_response(
    helper_type: str,
    helpers: list[dict[str, Any]],
    warnings: list[str],
    *,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    """One page of the listing: ``count`` is the page size and ``total_count``
    the full size, matching ``ha_list_services``."""
    label = "" if helper_type == "all" else f"{helper_type} "
    page = helpers[offset : offset + limit]
    response: dict[str, Any] = {
        "success": True,
        "helper_type": helper_type,
        "helpers": page,
        "message": f"Found {len(helpers)} {label}helper(s)",
    }
    if warnings:
        response["warnings"] = warnings
    response.update(build_pagination_metadata(len(helpers), offset, limit, len(page)))
    return response


def _rows_unanswered(client: Any, key: str) -> str:
    return _ROWS_UNANSWERED.format(key=key) + install_hint_if_absent(client)


def _raise_flow_requires_component(helper_type: str) -> NoReturn:
    """Raise the structured error for a flow helper when no component answers.

    A flow helper's options come only from the ha_mcp_tools component, so
    without it the listing is an error, never a silent empty list.
    """
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_NOT_INSTALLED,
            f"Listing '{helper_type}' (a flow-based helper) requires the "
            "ha_mcp_tools custom component, which serves each entry's options.",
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
            "the ha_mcp_tools custom component; without it, list a storage "
            "helper_type (input_boolean, counter, ...) instead.",
            context={"helper_type": "all"},
        )
    )
