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
from ..component_api import ask_component, get_component_caps
from ..component_config_entries import SCRUB_DEGRADED_WARNING, fetch_config_entries
from ..helper_flows import core_helper_domains, helper_integration_domains
from ..helpers import exception_to_structured_error, raise_tool_error
from ..response_helpers import build_pagination_metadata

# options_withheld on a custom helper integration's entry: nothing tells which
# of its options hold credentials.
_OPTIONS_WITHHELD_CUSTOM = "custom_integration"

_ROWS_UNANSWERED = (
    "The helpers carry no entity-registry rows ('{key}'): the ha_mcp_tools "
    "component adds them and did not answer (absent, outdated or failed)."
)


def listed_items(listed: Any) -> list[Any]:
    """The editable items of a ``<type>/list`` result.

    person/list nests them under "storage" (its "config" persons come from
    YAML); every other storage collection returns the list itself.
    """
    if isinstance(listed, dict):
        listed = listed.get("storage")
    return listed if isinstance(listed, list) else []


async def _core_list(client: Any, helper_type: str) -> list[dict[str, Any]]:
    """Core's ``<helper_type>/list``, one record per item.

    person/list groups its items (``{"storage": [...], "config": [...]}``); each
    item then carries its group as ``source``, so the listing pages as one list.
    """
    try:
        answer = await client.run_ws_command({"type": f"{helper_type}/list"})
    except HomeAssistantCommandError as err:
        exception_to_structured_error(err, context={"helper_type": helper_type})
    if isinstance(answer, dict):
        return [
            {**item, "source": group}
            for group, items in answer.items()
            for item in items
        ]
    return list(answer or [])


async def _storage_helper_records(
    client: Any, helper_type: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """A storage type's items, each with its entity-registry row beside as
    ``entity`` (``None`` when the registry holds none), and the warnings.

    The row is the one Core's collection keys by the item's id
    (``async_get_entity_id(type, type, id)``). When the component does not
    answer, the items go out as Core sent them, with a warning.
    """
    items = await _core_list(client, helper_type)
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


async def _yaml_helper_records(
    client: Any, helper_type: str | None, records: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Helpers configured in YAML, as Home Assistant's Helpers page lists them:
    the state of each entity a helper integration provides (``entity/source``)
    that Core does not mark ``editable``, leaving out restored states and the
    entities of ``records`` (the stored items and config entries listed).
    A domain whose config entries came without their entity rows is skipped."""
    held = _held(records)
    domains = await helper_integration_domains(client)
    # Config entries read without their entity rows: their entities are unknown.
    unknown = {r["domain"] for r in records if "entry_id" in r and "entities" not in r}
    sources = await client.run_ws_command({"type": "entity/source"})
    records = []
    for state in await client.get_states():
        entity_id = state.get("entity_id")
        domain = (sources.get(entity_id) or {}).get("domain")
        if domain not in domains or helper_type not in (None, domain):
            continue
        if domain in unknown:
            continue
        attributes = state.get("attributes") or {}
        if (
            entity_id in held
            or attributes.get("editable")
            or attributes.get("restored")
        ):
            continue
        records.append(
            {
                "entity_id": entity_id,
                "name": attributes.get("friendly_name", entity_id),
                "editable": False,
                "helper_type": domain,
            }
        )
    return records


async def yaml_helper(client: Any, entity_id: str) -> dict[str, Any] | None:
    """The record ha_config_list_helpers lists for ``entity_id`` when it is a
    helper configured in YAML; None otherwise, and without the component."""
    if await get_component_caps(client) is None:
        return None
    found = await ask_component(client, "registry_lookup", entity_ids=[entity_id])
    entered = {
        row["entity_id"]
        for row in (found or {}).get("entities", [])
        if row.get("config_entry_id")
    }
    return next(
        (
            record
            for record in await _yaml_helper_records(
                client, None, [{"entity": {"entity_id": e}} for e in entered]
            )
            if record["entity_id"] == entity_id
        ),
        None,
    )


def raise_yaml_helper(record: dict[str, Any]) -> NoReturn:
    """The set and remove tools' answer for a helper configured in YAML."""
    from ..flow_helper_lookup import YAML_HELPER_SUGGESTION  # import cycle

    raise_tool_error(
        create_error_response(
            ErrorCode.RESOURCE_NOT_FOUND,
            f"{record['entity_id']} is a {record['helper_type']} helper configured "
            "in YAML (ha_config_list_helpers lists it with editable: false); "
            "Home Assistant changes and removes it only in its YAML file.",
            context={
                "entity_id": record["entity_id"],
                "helper_type": record["helper_type"],
            },
            suggestions=[YAML_HELPER_SUGGESTION],
        )
    )


def _without_type(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if key != "helper_type"}


def _held(records: list[dict[str, Any]]) -> set[str]:
    """The entity_ids of stored items and config entries."""
    held = {(r.get("entity") or {}).get("entity_id") for r in records}
    held.update(e.get("entity_id") for r in records for e in r.get("entities") or [])
    return {entity_id for entity_id in held if entity_id}


async def _all_helper_records(client: Any) -> tuple[list[dict[str, Any]], list[str]]:
    """Every helper, each record with its ``helper_type`` beside.

    The storage types are the collections the component reads from Core; the
    flow helpers are Core's config entries of helper integrations. Requires
    the component.
    """
    from ..component_helper_collections import storage_helper_types  # import cycle

    flows = await _flow_helper_records(client, None)
    if flows is None:
        _raise_all_requires_component()
    flow_helpers, warnings = flows
    helpers: list[dict[str, Any]] = []
    for helper_type in sorted(await storage_helper_types(client)):
        records, type_warnings = await _storage_helper_records(client, helper_type)
        helpers.extend({**r, "helper_type": helper_type} for r in records)
        warnings.extend(w for w in type_warnings if w not in warnings)
    helpers.extend({**r, "helper_type": r["domain"]} for r in flow_helpers)
    helpers.extend(await _yaml_helper_records(client, None, helpers))
    return helpers, warnings


async def helper_records(
    client: Any, helper_type: str
) -> tuple[list[dict[str, Any]], list[str]]:
    """The records of a storage type, a flow type or "all", and the warnings."""
    from ..component_helper_collections import storage_helper_types  # import cycle

    if helper_type == "all":
        return await _all_helper_records(client)
    if helper_type in await storage_helper_types(client):
        records, warnings = await _storage_helper_records(client, helper_type)
    else:
        flows = await _flow_helper_records(client, helper_type)
        if flows is None:
            _raise_flow_requires_component(helper_type)
        records, warnings = flows
    if await get_component_caps(client) is None:
        return records, warnings
    yaml = await _yaml_helper_records(client, helper_type, records)
    return [*records, *(_without_type(r) for r in yaml)], warnings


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
