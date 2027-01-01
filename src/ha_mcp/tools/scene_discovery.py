"""Bounded scene discovery with verified storage keys and optional body search.

With the component, a query is answered by its scene search, the one
``ha_search`` uses; without it, by the scan here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ..client.rest.scenes import SceneResolution
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .component_registry_lookup import resolve_entities_via_component
from .no_component import no_component_only
from .search.state import fetch_states_via_component

logger = logging.getLogger(__name__)
CONFIG_SCAN_TIMEOUT = 10.0
CONFIG_SCAN_CONCURRENCY = 4
REGISTRY_CHUNK_SIZE = 500


async def _component_scenes(
    client: Any, bucket: str, **search: Any
) -> list[dict[str, Any]] | None:
    """The scenes in ``bucket`` of the component's ``search``, every page."""
    try:
        caps = await get_component_caps(client)
        if not component_supports(caps):
            return None
        assert caps is not None
        limit = caps.limits["max_results"]
        async with asyncio.timeout(CONFIG_SCAN_TIMEOUT):
            ws = await get_websocket_client(
                url=client.base_url,
                token=client.token,
                verify_ssl=getattr(client, "verify_ssl", None),
            )
            pages = await _component_scene_pages(ws, limit, bucket, search)
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        # The component's failure; the REST read only under the fallback setting.
        if is_unknown_command(exc):
            invalidate_caps(client)
        component_failed("ha_mcp_tools/search", f"not answered: {exc!r}", exc)
        return None
    if pages is None:
        component_failed("ha_mcp_tools/search", "incomplete scene inventory")
    return pages


async def _component_scene_pages(
    ws: Any, limit: int, bucket: str, search: dict[str, Any]
) -> list[dict[str, Any]] | None:
    """Read every page; discard incomplete or malformed snapshots."""
    more = "entity_has_more" if bucket == "entities" else "config_has_more"
    rows: dict[str, dict[str, Any]] = {}
    offset = 0
    while True:
        raw = await ws.send_command(
            "ha_mcp_tools/search",
            include_hidden=True,
            limit=limit,
            offset=offset,
            **search,
        )
        result = raw.get("result")
        if not isinstance(result, dict) or not isinstance(result.get(bucket), list):
            return None
        if not isinstance(result.get(more), bool):
            return None
        if result.get("partial") or result.get("diagnostics"):
            return None
        page = result[bucket]
        if not all(
            isinstance(row, dict) and str(row.get("entity_id", "")).startswith("scene.")
            for row in page
        ):
            return None
        previous_count = len(rows)
        rows.update((row["entity_id"], row) for row in page)
        if not result[more]:
            return list(rows.values())
        if len(rows) == previous_count:
            return None
        offset += len(page)


async def _registry_rows(
    client: Any, entity_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Read only scene registry entries when the component is available."""
    rows: list[dict[str, Any]] = []
    for start in range(0, len(entity_ids), REGISTRY_CHUNK_SIZE):
        result = await resolve_entities_via_component(
            client, entity_ids[start : start + REGISTRY_CHUNK_SIZE]
        )
        if result is None:
            rows = await _core_registry_rows(client)
            break
        rows.extend(result["entities"])
    requested = set(entity_ids)
    return {row["entity_id"]: row for row in rows if row.get("entity_id") in requested}


@no_component_only
async def _core_registry_rows(client: Any) -> list[dict[str, Any]]:
    try:
        rows: list[dict[str, Any]] = await client.run_ws_command(
            {"type": "config/entity_registry/list"}
        )
    except HomeAssistantCommandError as refusal:
        raise refusal.reworded(
            f"Could not read the scene entity registry: {refusal}"
        ) from refusal
    return rows


@no_component_only
async def _core_scene_states(client: Any) -> list[dict[str, Any]]:
    return [
        row
        for row in await client.get_states()
        if row["entity_id"].startswith("scene.")
    ]


async def _component_attributes(
    client: Any, entity_ids: list[str]
) -> dict[str, dict[str, Any]] | None:
    """Core's state attributes of each scene; the search rows carry none."""
    read = await fetch_states_via_component(client, entity_ids)
    if read is None:
        return None
    return {
        entity_id: state.get("attributes") or {}
        for entity_id, state in read["states"].items()
    }


async def _inventory(client: Any) -> list[dict[str, Any]]:
    """Join names and owning platforms; the storage key is Core's ``id`` attribute."""
    states = await _component_scenes(
        client, "entities", search_types=["entity"], domain_filter="scene"
    )
    attributes = (
        None
        if states is None
        else await _component_attributes(client, [row["entity_id"] for row in states])
    )
    if states is None or attributes is None:
        states = await _core_scene_states(client)
        attributes = {row["entity_id"]: row.get("attributes") or {} for row in states}
    registry = await _registry_rows(client, [row["entity_id"] for row in states])
    rows = []
    for state in states:
        entity_id = state["entity_id"]
        entry = registry.get(entity_id, {})
        # As the frontend's scene editor: a scene is editable when Core gives it an id.
        storage_id = attributes.get(entity_id, {}).get("id")
        rows.append(
            {
                "entity_id": entity_id,
                "name": state.get("friendly_name")
                or attributes.get(entity_id, {}).get("friendly_name")
                or entry.get("name")
                or entity_id,
                "platform": entry.get("platform"),
                "scene_id": None,
                "config_available": None if storage_id else False,
                "config_status": "not_checked" if storage_id else "not_editable",
                "_storage_id": storage_id,
            }
        )
    return sorted(rows, key=lambda row: row["entity_id"])


async def _mark_matches(client: Any, rows: list[dict[str, Any]], query: str) -> bool:
    """Set each row's match flags; whether the component's search answered.

    Without it, ``match_in_config`` is left to :func:`_scan_configs`. The storage
    key is what ha_config_get_scene itself takes, so it is matched on both routes.
    """
    found = (
        await _component_scenes(client, "scenes", search_types=["scene"], query=query)
        if query
        else None
    )
    fields = (
        ("_storage_id",) if found is not None else ("entity_id", "name", "_storage_id")
    )
    hits = {row["entity_id"]: row for row in found or ()}
    for row in rows:
        hit = hits.get(row["entity_id"], {})
        row["match_in_name"] = bool(hit.get("match_in_name")) or any(
            query in str(row[key] or "").casefold() for key in fields
        )
        row["match_in_config"] = bool(hit.get("match_in_config"))
    return found is not None


async def _read_config(client: Any, row: dict[str, Any], query: str) -> None:
    """Verify editable storage and search the exact body without returning it."""
    if row["config_status"] == "not_editable":
        return
    storage_id = row["_storage_id"]
    resolution = SceneResolution(
        storage_key=storage_id, registry_hit=True, platform=row["platform"]
    )
    try:
        envelope = await client.get_scene_config(
            row["entity_id"], resolution=resolution
        )
    except HomeAssistantAPIError as exc:
        if exc.status_code == 404:
            row.update(config_available=False, config_status="not_in_storage")
        else:
            row["config_status"] = "failed"
            logger.debug(
                "Scene config discovery failed for %s: %r", row["entity_id"], exc
            )
        return
    except (TimeoutError, OSError, HomeAssistantConnectionError) as exc:
        row["config_status"] = "failed"
        logger.debug("Scene config discovery failed for %s: %r", row["entity_id"], exc)
        return
    if not isinstance(envelope, dict):
        row["config_status"] = "failed"
        logger.debug(
            "Scene config discovery returned a malformed envelope for %s",
            row["entity_id"],
        )
        return
    config = envelope.get("config", envelope)
    if not isinstance(config, dict):
        row["config_status"] = "failed"
        logger.debug(
            "Scene config discovery returned a malformed config for %s",
            row["entity_id"],
        )
        return
    try:
        if query:
            row["match_in_config"] = (
                query in json.dumps(config, ensure_ascii=False).casefold()
            )
    except (TypeError, ValueError) as exc:
        row["config_status"] = "failed"
        logger.debug(
            "Scene config discovery could not serialize %s: %r",
            row["entity_id"],
            exc,
        )
        return
    row.update(
        scene_id=envelope.get("scene_id") or config.get("id") or resolution.storage_key,
        config_available=True,
        config_status="available",
    )


async def _scan_configs(
    client: Any, rows: list[dict[str, Any]], query: str
) -> dict[str, int]:
    """Bound concurrent config reads and cancel outstanding work at the deadline."""
    candidates = iter(row for row in rows if row["config_status"] != "not_editable")

    async def worker() -> None:
        for row in candidates:
            await _read_config(client, row, query)

    tasks = [asyncio.create_task(worker()) for _ in range(CONFIG_SCAN_CONCURRENCY)]
    try:
        async with asyncio.timeout(CONFIG_SCAN_TIMEOUT):
            await asyncio.gather(*tasks)
    except TimeoutError:
        logger.debug(
            "Scene config scan reached its deadline; returning partial results"
        )
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return {
        "checked": sum(row["config_status"] == "available" for row in rows),
        "failed": sum(row["config_status"] == "failed" for row in rows),
        "not_scanned": sum(row["config_status"] == "not_checked" for row in rows),
        "not_in_storage": sum(row["config_status"] == "not_in_storage" for row in rows),
        "not_editable": sum(row["config_status"] == "not_editable" for row in rows),
    }


async def discover_scenes(
    client: Any, *, query: str | None, search_in_config: bool, limit: int, offset: int
) -> dict[str, Any]:
    """List compact scene metadata, optionally matching their configuration."""
    rows = await _inventory(client)
    query_text = (query or "").strip().casefold()
    searched = await _mark_matches(client, rows, query_text)
    # The component's search has read the bodies already.
    content_search = bool(query_text and search_in_config and not searched)
    if not content_search:
        rows = [
            row
            for row in rows
            if row["match_in_name"] or (search_in_config and row["match_in_config"])
        ]
    scan = await _scan_configs(
        client,
        rows if content_search else rows[offset : offset + limit],
        query_text if content_search else "",
    )
    if content_search:
        rows = [row for row in rows if row["match_in_name"] or row["match_in_config"]]
    page = rows[offset : offset + limit]
    has_more = offset + len(page) < len(rows)
    result: dict[str, Any] = {
        "success": True,
        "action": "list",
        "scenes": [
            {key: value for key, value in row.items() if not key.startswith("_")}
            for row in page
        ],
        "count": len(page),
        "total": len(rows),
        "total_is_exact": not (
            content_search
            and (scan["failed"] or scan["not_scanned"] or scan["not_in_storage"])
        ),
        "limit": limit,
        "offset": offset,
        "has_more": has_more,
        "next_offset": offset + len(page) if has_more else None,
        "config_scan": scan,
    }
    if content_search:
        result["config_search_scope"] = (
            "Scenes Home Assistant's scene editor can edit; the bodies of other scenes are unavailable"
        )
    if (
        scan["failed"]
        or scan["not_scanned"]
        or (content_search and scan["not_in_storage"])
    ):
        result["partial"] = True
        result["partial_reason"] = (
            "Some scene configs could not be read within the bounded scan; config metadata and content matches are not exhaustive."
        )
    return result
