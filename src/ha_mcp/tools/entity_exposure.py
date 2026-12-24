"""Voice-assistant exposure reads for ``ha_get_entity``.

Core keeps exposure in two places: an entity with a registry entry stores it in
the entry's ``options`` (which ``ha_get_entity`` already returns), and an entity
without one in Core's separate exposed-entities store. This module serves the
listing of exposed entities and the rows for entities without a registry entry.
Writes go through ``ha_set_entity`` (``expose_to``).
"""

import asyncio
from collections import Counter
from typing import Any, NamedTuple

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantError,
)
from .component_api import ask_component
from .entity_registry_reads import get_entries_raw
from .helpers import (
    core_error_message,
    extract_tool_error_message,
    get_entity_state_or_none,
    ha_error_code_field,
    tool_error_ha_code,
)
from .no_component import no_component_only

# State reads one bulk lookup keeps in flight, so a long list of ids without
# a registry entry does not take every connection of the client's pool.
STATE_READS_AT_ONCE = 10

# Why ha_get_entity finds nothing for an entity Home Assistant has a state for.
STATE_ONLY = (
    "no registry entry and no stored exposure settings; the entity has a state, "
    "which ha_get_state reads"
)


def list_exposures(
    exposed_entities: dict[str, Any],
    assistant: str | None,
) -> dict[str, Any]:
    """The exposed entities, all or those exposed to one assistant."""
    filtered = exposed_entities
    if assistant is not None:
        filtered = {
            eid: settings
            for eid, settings in exposed_entities.items()
            if settings.get(assistant)
        }
    response: dict[str, Any] = {
        "success": True,
        "exposed_entities": filtered,
        "count": len(filtered),
    }
    if assistant is None:
        response["summary"] = dict(
            Counter(asst for settings in filtered.values() for asst in settings)
        )
    return response


class Unregistered(NamedTuple):
    """An entity without a registry entry that Home Assistant knows.

    ``store_id`` is the id Core keeps its exposure under, ``exposure`` what
    ``ha_get_entity`` shows of it: ``None`` when Core stores nothing. Without the
    component that looks like a stored "not exposed", so ``exposed_to`` is then
    empty instead.
    """

    store_id: str
    exposure: dict[str, Any] | None


def _exposure_fields(exposed_to: dict[str, Any]) -> dict[str, Any]:
    return {"exposed_to": exposed_to, "is_exposed_anywhere": bool(exposed_to)}


async def unregistered_lookup(
    client: Any, entity_ids: list[str]
) -> dict[str, Unregistered]:
    """Each id without a registry entry that Home Assistant knows; any other id
    is left out, so the caller reports it as not found.

    The component passes on Core's settings for the id, a stored "not exposed"
    included. Raises HomeAssistantError or ToolError when they cannot be read,
    since whether Home Assistant knows the ids is then still open.
    """
    if not entity_ids:
        return {}
    reply = await ask_component(client, "exposure_settings", entity_ids=entity_ids)
    if reply is None:
        return await _unregistered_without_component(client, entity_ids)
    known: dict[str, Unregistered] = {}
    for sent, found in reply["entities"].items():
        settings = found["settings"]
        exposure = None
        if settings is not None:
            exposed_to = {
                a: True for a, s in settings.items() if s.get("should_expose")
            }
            exposure = {"options": settings, **_exposure_fields(exposed_to)}
        known[sent] = Unregistered(found["entity_id"], exposure)
    return known


@no_component_only
async def _unregistered_without_component(
    client: Any, entity_ids: list[str]
) -> dict[str, Unregistered]:
    """The same from Core's exposure list and the states.

    Core reads the exposure of an entity with a state under the state's id;
    an id without a state is known when Core's ``expose_entity/list`` lists it
    as sent, which it does while some assistant has it stored as exposed.
    """
    in_flight = asyncio.Semaphore(STATE_READS_AT_ONCE)

    async def bounded_state_entity_id(entity_id: str) -> str | None:
        async with in_flight:
            return await _state_entity_id(client, entity_id)

    async def exposed_list() -> dict[str, dict[str, bool]]:
        try:
            listed = await client.run_ws_command(
                {"type": "homeassistant/expose_entity/list"}
            )
        except HomeAssistantCommandError as refusal:
            raise refusal.reworded(
                "Command failed: reading the exposed entities failed: "
                + core_error_message(refusal)
            ) from refusal
        exposed: dict[str, dict[str, bool]] = listed["exposed_entities"]
        return exposed

    exposed_entities, state_ids = await asyncio.gather(
        exposed_list(),
        asyncio.gather(*(bounded_state_entity_id(eid) for eid in entity_ids)),
    )
    known: dict[str, Unregistered] = {}
    for eid, state_id in zip(entity_ids, state_ids, strict=True):
        key = state_id or (eid if eid in exposed_entities else None)
        if key is not None:
            known[eid] = Unregistered(
                key, _exposure_fields(exposed_entities.get(key) or {})
            )
    return known


async def get_entries_or_unregistered(
    client: Any, entity_ids: list[str]
) -> tuple[
    dict[str, dict[str, Any]], dict[str, Unregistered], dict[str, dict[str, str]]
]:
    """Registry entries, the ids without one that Home Assistant knows (as
    ``unregistered_lookup`` returns them), and the failure row fields (as
    ``get_entries_raw`` gives them) of every id without a registry entry.

    When the lookup fails, each id without a registry entry gets that failure
    as its error, with the failure's code as ``ha_error_code`` if it has one,
    since whether Home Assistant knows it is still open.
    """
    found, errors, missing = await get_entries_raw(client, entity_ids)
    try:
        known = await unregistered_lookup(client, missing)
    except (HomeAssistantError, ToolError) as exc:
        known = {}
        if isinstance(exc, ToolError):
            reason, code = extract_tool_error_message(exc), tool_error_ha_code(exc)
        else:
            reason, code = str(exc), getattr(exc, "code", None)
        unchecked = (
            "no registry entry, and checking whether Home Assistant knows it "
            f"failed: {reason}"
        )
        code_field = ha_error_code_field(code)
        errors.update({eid: {"error": unchecked, **code_field} for eid in missing})
    errors.update({eid: {"error": STATE_ONLY} for eid in known})
    return found, known, errors


def unregistered_row(
    entity_id: str, known: dict[str, Unregistered]
) -> dict[str, Any] | None:
    """ha_get_entity's answer for an entity without a registry entry, if Home
    Assistant stores exposure settings for it."""
    entity = known.get(entity_id)
    if entity is None or entity.exposure is None:
        return None
    return {"entity_id": entity_id, "entity_entry": None, **entity.exposure}


async def _state_entity_id(client: Any, entity_id: str) -> str | None:
    """The id the entity's state carries, or None when it has no state (a 404)."""
    state = await get_entity_state_or_none(client, entity_id)
    if state is None:
        return None
    state_id: str = state["entity_id"]
    return state_id
