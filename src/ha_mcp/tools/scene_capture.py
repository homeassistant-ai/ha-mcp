"""Capture entities' current states into a scene config, as the scene editor does."""

from __future__ import annotations

from typing import Any, NoReturn

from ..client.exceptions import (
    HomeAssistantAPIError,
    HomeAssistantError,
)
from ..errors import ErrorCode, create_error_response
from .component_advice import component_remedy
from .component_api import ask_component
from .component_devices import fetch_device_via_component
from .helpers import exception_to_structured_error, raise_tool_error
from .no_component import no_component_only
from .search.state import fetch_states_via_component


async def _read_states(client: Any, entity_ids: list[str]) -> list[dict[str, Any]]:
    """The states Core answers for ``entity_ids``: one component frame, or one
    REST read per id when the component path returns ``None``; a REST 404 is
    skipped, any other REST failure raises."""
    if not entity_ids:
        return []
    component = await fetch_states_via_component(client, entity_ids)
    if component is not None:
        return list(component["states"].values())
    return await _core_states(client, entity_ids)


@no_component_only
async def _core_states(client: Any, entity_ids: list[str]) -> list[dict[str, Any]]:
    states: list[dict[str, Any]] = []
    for entity_id in entity_ids:
        try:
            states.append(await client.get_entity_state(entity_id))
        except HomeAssistantError as e:
            if not (isinstance(e, HomeAssistantAPIError) and e.status_code == 404):
                exception_to_structured_error(
                    e,
                    context={"action": "capture", "entity_id": entity_id},
                    suggestions=[
                        (
                            f"Reading {entity_id}'s state to capture it failed; "
                            "retry, or capture without it"
                        )
                    ],
                )
    return states


def _refuse_without_component(read: str, context: dict[str, Any]) -> NoReturn:
    """capture_devices without the component's ``read``: nothing is written."""
    raise_tool_error(
        create_error_response(
            ErrorCode.COMPONENT_NOT_INSTALLED,
            f"capture_devices needs the ha_mcp_tools component's {read}. Nothing was written.",
            suggestions=[
                component_remedy(),
                (
                    "Or capture the device's entities with capture_entities; "
                    "the scene editor then lists them as single entities"
                ),
            ],
            context=context,
        )
    )


async def _device_members(
    client: Any, device_ids: list[str], problems: list[dict[str, Any]]
) -> dict[str, list[str]]:
    """Each device's entities as the scene editor's device picker lists them:
    its registry entries with no entity category, not hidden, outside the
    domains the editor ignores, which the component reads from the installed
    frontend. The rows come from the component's device read; an unknown
    device is added to ``problems``."""
    members: dict[str, list[str]] = {}
    if not device_ids:
        return members
    editor = await ask_component(client, "scene_ignored_domains")
    if editor is None:
        _refuse_without_component(
            "read of the domains the scene editor ignores",
            {"device_ids": device_ids},
        )
    ignored = editor["domains"]
    for device_id in device_ids:
        reply = await fetch_device_via_component(
            client, device_id, include_entities=True
        )
        if reply is None or not isinstance(reply.get("entities"), list):
            _refuse_without_component("device read", {"device_id": device_id})
        if reply["device"] is None:
            problems.append(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"Device not found: {device_id}; nothing was written",
                    suggestions=["Use ha_search to find the device_id"],
                    context={"device_id": device_id},
                )
            )
            continue
        members[device_id] = [
            row["entity_id"]
            for row in reply["entities"]
            if not row.get("entity_category")
            and not row.get("hidden_by")
            and row["entity_id"].split(".")[0] not in ignored
        ]
    return members


def _as_saved(state: dict[str, Any]) -> dict[str, Any]:
    """A state as the scene editor stores it."""
    return {**state.get("attributes", {}), "state": state["state"]}


async def read_captures(
    client: Any,
    entity_ids: list[str],
    device_ids: list[str],
    problems: list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    """The current states of ``entity_ids`` and of the devices' entities, keyed
    by Core's entity_id, as the scene editor stores them: a state with all its
    attributes. A device entity without a state is skipped, as the editor skips
    it; the second value maps each device to the entity_ids captured from it. An
    unknown device and a picked entity without a state are added to
    ``problems``."""
    devices = await _device_members(client, device_ids, problems)
    member_ids = [e for members in devices.values() for e in members]
    states = await _read_states(client, list(dict.fromkeys([*entity_ids, *member_ids])))
    # Core finds a differently cased id; the entry is keyed as Core names it.
    captured = {state["entity_id"]: _as_saved(state) for state in states}
    for entity_id in entity_ids:
        if entity_id.lower() in captured:
            continue
        try:  # Core's own answer for an entity without a state
            state = await client.get_entity_state(entity_id)
        except HomeAssistantAPIError as refusal:
            problems.append(
                exception_to_structured_error(
                    refusal,
                    context={"action": "capture", "entity_id": entity_id},
                    suggestions=["Use ha_search to find the entity_ids"],
                    raise_error=False,
                )
            )
        else:
            captured[state["entity_id"]] = _as_saved(state)
    given = {
        device: [e for e in members if e in captured]
        for device, members in devices.items()
    }
    return captured, given


def merge_captures(
    config: dict[str, Any], captured: dict[str, dict[str, Any]], entity_ids: list[str]
) -> None:
    """Write ``captured`` into ``config['entities']`` as the scene editor saves:
    an entity picked on its own (in ``entity_ids``) that is new to the scene is
    marked ``entity_only`` in ``metadata``, a device's entity is not. A
    captured state replaces the entity's entry; an entity already in the scene
    keeps its metadata. An ``entities`` or ``metadata`` that is no dict is left
    for Core to refuse."""
    entities = config.setdefault("entities", {})
    metadata = config.setdefault("metadata", {})
    if not isinstance(entities, dict) or not isinstance(metadata, dict):
        return
    picked = {e.lower() for e in entity_ids}
    for entity_id, state in captured.items():
        # A differently cased stored key is this entity too; it keeps its metadata.
        for key in [k for k in entities if k != entity_id and k.lower() == entity_id]:
            entities.setdefault(entity_id, entities.pop(key))
            if key in metadata:
                metadata.setdefault(entity_id, metadata.pop(key))
        if entity_id not in entities and entity_id in picked:
            metadata[entity_id] = {"entity_only": True}
        entities[entity_id] = state


def report_devices(result: dict[str, Any], by_device: dict[str, list[str]]) -> None:
    """Add what each captured device gave to ``result``, with a hint for the
    devices that gave nothing, after any hint the result already has."""
    if not by_device:
        return
    result["captured_devices"] = by_device
    if empty := [device for device, got in by_device.items() if not got]:
        hint = f"HA-MCP hint: {', '.join(empty)} may have no entity the scene editor saves."
        result["hint"] = " ".join(filter(None, [result.get("hint"), hint]))
