"""Voice-assistant exposure reads for ``ha_get_entity``.

Core keeps exposure in two places: an entity with a registry entry stores it in
the entry's ``options`` (which ``ha_get_entity`` already returns), and an entity
without one in Core's separate exposed-entities store. This module serves the
listing of exposed entities and the rows for entities without a registry entry.
Writes go through ``ha_set_entity`` (``expose_to``).
"""

import asyncio
from collections import Counter
from typing import Any

from ..client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantError,
)
from .entity_registry_reads import _extract_ws_error, get_entries_raw
from .helpers import (
    core_error_message,
    get_entity_state_or_none,
    ha_error_code_field,
)

# State reads one bulk lookup keeps in flight, so a long list of ids without
# a registry entry does not take every connection of the client's pool.
STATE_READS_AT_ONCE = 10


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


async def unregistered_lookup(
    client: Any, entity_ids: list[str]
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Each id without a registry entry that Home Assistant knows, with its key
    in Core's exposed-entities store and its ``exposed_to`` map.

    Core reads the exposure of an entity with a state under the state's id;
    an id without a state is known when Core's ``expose_entity/list`` lists it
    as sent, which it does while some assistant has it stored as exposed. Any
    other id is left out, so the caller reports it as not found.

    Raises HomeAssistantError when the store or a state cannot be read, since
    whether Home Assistant knows the ids is then still open.
    """
    if not entity_ids:
        return {}
    in_flight = asyncio.Semaphore(STATE_READS_AT_ONCE)

    async def bounded_state_entity_id(entity_id: str) -> str | None:
        async with in_flight:
            return await _state_entity_id(client, entity_id)

    reply, *state_ids = await asyncio.gather(
        client.send_websocket_message({"type": "homeassistant/expose_entity/list"}),
        *(bounded_state_entity_id(eid) for eid in entity_ids),
    )
    if not reply.get("success"):
        # A command error with no more specific code is SERVICE_CALL_FAILED.
        raise HomeAssistantCommandError.from_reply(
            reply,
            "Command failed: reading the exposed entities failed: "
            + core_error_message(_extract_ws_error(reply)),
        )
    exposed_entities = (reply.get("result") or {}).get("exposed_entities") or {}
    known: dict[str, tuple[str, dict[str, Any]]] = {}
    for eid, state_id in zip(entity_ids, state_ids, strict=True):
        key = state_id or (eid if eid in exposed_entities else None)
        if key is not None:
            known[eid] = (key, exposed_entities.get(key) or {})
    return known


async def get_entries_or_unregistered(
    client: Any, entity_ids: list[str]
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, tuple[str, dict[str, Any]]],
    dict[str, dict[str, str]],
]:
    """Registry entries, the ids without one that Home Assistant knows (as
    ``unregistered_lookup`` returns them), and the failure row fields (as
    ``get_entries_raw`` gives them) of every other id.

    When the lookup fails, each id without a registry entry gets that failure
    as its error, with the failure's code as ``ha_error_code`` if it has one,
    since whether Home Assistant knows it is still open.
    """
    found, errors, missing = await get_entries_raw(client, entity_ids)
    try:
        known = await unregistered_lookup(client, missing)
    except HomeAssistantError as exc:
        known = {}
        unchecked = (
            "no registry entry, and checking whether Home Assistant knows it "
            f"failed: {exc}"
        )
        code_field = ha_error_code_field(getattr(exc, "code", None))
        errors.update({eid: {"error": unchecked, **code_field} for eid in missing})
    return found, known, errors


def unregistered_row(entity_id: str, exposed_to: dict[str, Any]) -> dict[str, Any]:
    """ha_get_entity's answer for an entity without a registry entry."""
    return {
        "entity_id": entity_id,
        "entity_entry": None,
        "exposed_to": exposed_to,
        "is_exposed_anywhere": bool(exposed_to),
    }


async def _state_entity_id(client: Any, entity_id: str) -> str | None:
    """The id the entity's state carries, or None when it has no state (a 404)."""
    state = await get_entity_state_or_none(client, entity_id)
    if state is None:
        return None
    state_id: str = state["entity_id"]
    return state_id
