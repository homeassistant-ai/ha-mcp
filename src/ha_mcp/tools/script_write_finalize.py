"""The save of a script's config, and the steps after it."""

from typing import Any

from .config_write_helpers import apply_entity_category
from .entity_registration import post_write_entity
from .helpers import read_or_warn
from .stored_items import read_stored, save_stored
from .ws_waiters import verify_entity_registered


async def save_script(
    client: Any,
    config: dict[str, Any],
    script_id: str,
    key: str,
    version: str | None,
) -> dict[str, Any]:
    """Save ``config`` under ``key`` through Core's editor, which saves over
    ``version`` alone when one is given, or else through its REST API, which
    compares nothing. ``script_id`` names a script without an alias."""
    config.setdefault("alias", script_id.removeprefix("script."))
    saved = await save_stored(client, "script", key, config, version)
    result: dict[str, Any] = {"script_id": key}
    if saved is not None:
        result["config_hash"] = saved.version
        if saved.entity_id:
            result["entity_id"] = saved.entity_id
        saved.warn_not_loaded(result)
        return result
    result |= await client.upsert_script_config(config, script_id, resolved_id=key)
    warnings: list[str] = []
    stored = await read_or_warn(
        read_stored(client, "script", key),
        None,
        warnings,
        "the saved script",
        after_write=True,
    )
    if stored is not None:
        result["config_hash"] = stored.version
    if warnings:
        result["warnings"] = warnings
    return result


async def finalize_script_write(
    client: Any,
    result: dict[str, Any],
    script_id: str,
    wait: bool,
    category: str | None,
) -> None:
    """Resolve the saved script's entity, wait for it and apply a category."""
    if not wait and category is None:
        return
    entity_id = result.get("entity_id") or await post_write_entity(
        client,
        result["script_id"],
        "script",
        result,
        wait=wait,
        category=category,
        caller_id=script_id,
    )
    if entity_id is None:
        return
    result["entity_id"] = entity_id
    if wait:
        await verify_entity_registered(client, entity_id, result)
    if category is not None:
        await apply_entity_category(client, entity_id, category, "script", result)
