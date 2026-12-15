"""Entity registry reads: chunked get_entries, the component's enrichment, the
unique_id resolver, NotInRegistry.

``config/entity_registry/get_entries`` is read in chunks that keep each
WebSocket frame under the size cap, and an id Core holds no entry for is told
apart from a failed read.
"""

import asyncio
import logging
from typing import Any

from ..client.rest_client import _NO_ANSWER_ERRORS
from ..errors import ErrorCode, create_error_response
from .component_advice import component_unusable_warning
from .component_api import (
    ask_component,
    component_failed,
    get_component_caps,
)
from .component_config_reads import fetch_entity_lookup_via_component
from .helpers import ha_error_code_field, raise_core_refusal, raise_tool_error
from .no_component import no_component_only

logger = logging.getLogger(__name__)

# Bounds the per-frame size of a bulk config/entity_registry/get_entries call
# (extended entries, ~1KB each) so a large id list can't produce an over-cap
# WebSocket frame. Typical bulk calls fit in a single chunk (one WS message).
GET_ENTRIES_CHUNK_SIZE = 500

WS_ENTITY_ENRICH = "ha_mcp_tools/entity_enrich"

# The per-id error of an id get_entries returns no entry for.
_NOT_IN_REGISTRY = "Entity not found"


class NotInRegistry(LookupError):
    """Core's entity registry holds no entry for the entity (``not_found``)."""


def _extract_ws_error(result: dict[str, Any]) -> str:
    """Pull a user-readable message out of a failed WebSocket response.

    Falls back to a static placeholder + warning log when HA returns an
    empty or malformed error envelope, so the user-facing message never
    degrades to literal "{}".
    """
    error = result.get("error")
    if isinstance(error, dict):
        msg = error.get("message")
        if isinstance(msg, str) and msg:
            return msg
    elif isinstance(error, str) and error:
        return error
    logger.warning("HA WS response had no usable error detail: %r", result)
    return "no error detail returned by Home Assistant"


async def get_entries_raw(
    client: Any, entity_ids: list[str]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, str]], list[str]]:
    """Bulk-fetch registry entries via chunked config/entity_registry/get_entries.

    Returns ``(raw_entries, errors, absent)``: ``raw_entries`` maps a found
    entity_id to HA's raw extended registry dict; ``errors`` maps a failed
    entity_id to its failure row fields, ``error`` and, when Core refused,
    Core's code as ``ha_error_code``. Every id sent lands in exactly one of
    the two: a ``null`` in HA's entries map (id not in the registry) gives it
    ``_NOT_IN_REGISTRY`` as its error, and a failed chunk gives each of its
    ids that failure. ``absent`` lists, in the order sent, the ids Core
    answered with a ``null``, so a caller tells them apart from a failed read
    without reading the error text; each also has its row in ``errors``.
    """
    raw: dict[str, dict[str, Any]] = {}
    errors: dict[str, dict[str, str]] = {}
    absent: list[str] = []
    if not entity_ids:
        return raw, errors, absent

    chunks = [
        entity_ids[i : i + GET_ENTRIES_CHUNK_SIZE]
        for i in range(0, len(entity_ids), GET_ENTRIES_CHUNK_SIZE)
    ]
    responses = await asyncio.gather(
        *(
            client.send_websocket_message(
                {
                    "type": "config/entity_registry/get_entries",
                    "entity_ids": chunk,
                }
            )
            for chunk in chunks
        ),
        return_exceptions=True,
    )
    for chunk, resp in zip(chunks, responses, strict=True):
        if isinstance(resp, BaseException) and not isinstance(resp, Exception):
            # Never swallow cancellation/shutdown into per-entity errors.
            raise resp
        if isinstance(resp, dict) and resp.get("success"):
            result_map = resp.get("result") or {}
            for eid in chunk:
                # Core lowercases the ids it is sent and keys its reply so.
                entry = result_map.get(eid.lower())
                if entry is None:
                    errors[eid] = {"error": _NOT_IN_REGISTRY}
                    absent.append(eid)
                else:
                    raw[eid] = entry
            continue
        # Whole-chunk failure (WS raised, or success=False): each id in the
        # chunk gets that failure as its error.
        if isinstance(resp, dict):
            failure = {
                "error": _extract_ws_error(resp),
                **ha_error_code_field(resp.get("error_code")),
            }
        else:
            failure = {"error": str(resp)}
        for eid in chunk:
            errors[eid] = dict(failure)
    # A repeated id is looked up once.
    return raw, errors, list(dict.fromkeys(absent))


async def read_enrichment(
    client: Any, entity_ids: list[str], without: str
) -> tuple[dict[str, dict[str, Any]], str | None]:
    """The component's ``entity_enrich`` fields by id, and a warning when there are none.

    The warning says ``without``, what the reply lacks, and why: no component
    answered (install it), or, with ``legacy_component_fallback`` on, it is outdated
    or failed its command, which raises otherwise. A component that could not be
    asked raises ``ComponentDiscoveryError``. The ids go in ``GET_ENTRIES_CHUNK_SIZE`` chunks, so no frame
    passes the WebSocket cap.
    """
    if not entity_ids:
        return {}, None
    # Read before the fetch: an unknown_command there drops the cached caps.
    # Strict, so a refused or failed probe is not taken for no component.
    caps = await get_component_caps(client, strict=True)
    enriched: dict[str, dict[str, Any]] = {}
    for i in range(0, len(entity_ids), GET_ENTRIES_CHUNK_SIZE):
        chunk = entity_ids[i : i + GET_ENTRIES_CHUNK_SIZE]
        try:
            reply = await ask_component(client, "entity_enrich", entity_ids=chunk)
        except _NO_ANSWER_ERRORS as exc:
            component_failed(WS_ENTITY_ENRICH, f"not answered: {exc!r}", exc)
            reply = None
        if reply is not None and not isinstance(reply.get("entities"), dict):
            component_failed(WS_ENTITY_ENRICH, "malformed result")
            reply = None
        if reply is None:
            return {}, component_unusable_warning(caps, without)
        enriched.update(reply["entities"])
    return enriched, None


@no_component_only
async def _scan_for_unique_id(
    client: Any, unique_id: str, domain: str | None, platform: str | None
) -> list[str]:
    """The ids with the unique_id, from Core's whole entity registry."""
    list_resp = await client.send_websocket_message(
        {"type": "config/entity_registry/list"}
    )
    if not list_resp.get("success"):
        raise_core_refusal(
            "Failed to list entity registry",
            list_resp,
            {"unique_id": unique_id},
            ["Check Home Assistant connection and retry"],
        )
    return [
        entry.get("entity_id") or ""
        for entry in list_resp.get("result") or []
        if entry.get("unique_id") == unique_id
        and (domain is None or (entry.get("entity_id") or "").split(".")[0] == domain)
        and (platform is None or entry.get("platform") == platform)
    ]


async def resolve_by_unique_id(
    client: Any,
    unique_id: str,
    domain: str | None,
    platform: str | None,
) -> dict[str, Any]:
    """Resolve a stable unique_id to its entity_id(s) and their full entries.

    Several entities can carry the same unique_id — every match is returned
    with a ``matches`` count so callers can disambiguate. ``domain`` /
    ``platform`` narrow the match set when provided.
    """
    rows = await fetch_entity_lookup_via_component(
        client, unique_id, domain=domain, platform=platform
    )
    matches = (
        await _scan_for_unique_id(client, unique_id, domain, platform)
        if rows is None
        else [row["entity_id"] for row in rows]
    )

    if not matches:
        filters = {"unique_id": unique_id}
        if domain is not None:
            filters["domain"] = domain
        if platform is not None:
            filters["platform"] = platform
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                f"No entity found with unique_id '{unique_id}'"
                + (
                    f" (domain={domain}, platform={platform})"
                    if domain is not None or platform is not None
                    else ""
                ),
                context=filters,
                suggestions=[
                    "unique_id must match exactly — it is the integration's "
                    + "internal id, not the entity_id",
                    "Drop the domain/platform filters if you set them",
                    "Use ha_search() to browse entities and their platforms",
                ],
            )
        )

    # The matches lack the extended fields (e.g. aliases, capabilities).
    raw_map, errors, _ = await get_entries_raw(client, matches)
    if errors:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"Failed to read the entries matching unique_id '{unique_id}'",
                context={"unique_id": unique_id, "errors": errors},
                suggestions=["Check Home Assistant connection and retry"],
            )
        )
    entries = [raw_map[eid] for eid in matches]
    response: dict[str, Any] = {
        "success": True,
        "unique_id": unique_id,
        "matches": len(entries),
        "entity_entries": entries,
    }
    if domain is not None:
        response["domain"] = domain
    if platform is not None:
        response["platform"] = platform
    return response
