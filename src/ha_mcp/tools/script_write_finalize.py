"""Post-write finalization for script config writes."""

from typing import Any

from ..utils.config_hash import compute_config_hash
from .config_write_helpers import apply_entity_category
from .entity_registration import post_write_entity
from .helpers import read_or_warn
from .ws_waiters import verify_entity_registered


async def finalize_script_write(
    client: Any,
    result: dict[str, Any],
    script_id: str,
    resolved_key: str | None,
    wait: bool,
    category: str | None,
) -> None:
    """Hash the config Core stored (read by key: no registry read), then
    resolve, wait, and apply a category; a failed read only adds a warning."""
    warnings: list[str] = result.pop("warnings", [])
    readback = await read_or_warn(
        client.get_script_config(script_id, result["script_id"]),
        None,
        warnings,
        "the saved script",
        after_write=True,
    )
    if readback is not None:
        result["config_hash"] = compute_config_hash(readback["config"])
    if warnings:
        result["warnings"] = warnings
    if not wait and not category:
        return
    storage_key = result.get("script_id") or resolved_key or script_id
    entity_id = await post_write_entity(
        client,
        storage_key,
        "script",
        result,
        wait=wait,
        category=category,
        caller_id=script_id,
    )
    if entity_id:
        result["entity_id"] = entity_id
    if wait and entity_id:
        await verify_entity_registered(client, entity_id, result)
    if category and entity_id:
        await apply_entity_category(client, entity_id, category, "script", result)
