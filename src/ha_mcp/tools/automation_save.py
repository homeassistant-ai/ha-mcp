"""The config write of ``ha_config_set_automation``: save, reload, new hash."""

from __future__ import annotations

import time
from typing import Any

from ..client.rest.automations import automation_body
from ..client.rest_client import HomeAssistantAPIError, HomeAssistantError
from .automation_errors import raise_if_core_rejected
from .best_practice_checker import BestPracticeCheckResult
from .helpers import read_or_warn, step_error
from .stored_items import read_stored, save_stored


async def _save(
    client: Any,
    config: dict[str, Any],
    config_id: str,
    version: str | None,
    created: bool,
    acts: bool,
) -> tuple[dict[str, Any], bool]:
    """Write through Core's editor, else its REST API: the result, and whether
    the caller, when it ``acts`` on the entity next, has to reload it first."""
    body = automation_body(config, config_id)
    saved = await save_stored(client, "automation", config_id, body, version)
    if saved is not None:
        result: dict[str, Any] = {
            "unique_id": config_id,
            "entity_id": saved.entity_id,
            "config_hash": saved.version,
        }
        if created and saved.entity_id is None:
            result["entity_not_verified"] = True
        if not acts:
            saved.warn_not_loaded(result)
        return result, acts and saved.reload_error is not None
    result = await client.upsert_automation_config(
        config, config_id, _resolved=True, wait_for_entity=created
    )
    warnings: list[str] = []
    stored = await read_or_warn(
        read_stored(client, "automation", config_id),
        None,
        warnings,
        "the saved automation",
        after_write=True,
    )
    if warnings:
        result["warnings"] = warnings
    result["config_hash"] = stored.version if stored else None
    return result, acts


async def save_automation(
    client: Any,
    config: dict[str, Any],
    config_id: str | None,
    version: str | None,
    operation: str,
    *,
    entity_id: str | None,
    bp_warnings: BestPracticeCheckResult,
    enabled: bool | None,
    run_actions: bool,
) -> tuple[dict[str, Any], bool]:
    """Save ``config`` under ``config_id`` (a generated one without it). Core's
    editor saves over ``version`` alone when one is given; its REST API
    compares nothing.

    A config Core refuses is VALIDATION_FAILED with Core's text. Returns the
    result, with ``operation`` and ``config_hash``, and whether ``run_actions``
    still holds: before the reload, the entity would run the old config.
    """
    try:
        result, reload = await _save(
            client,
            config,
            config_id or str(int(time.time() * 1000)),
            version,
            operation == "created",
            enabled is not None or run_actions,
        )
    except HomeAssistantAPIError as e:
        await raise_if_core_rejected(
            client,
            e,
            config,
            context={"entity_id": entity_id},
            bp_warnings=bp_warnings,
        )
        raise
    result["operation"] = operation
    if reload:
        # Queued behind the reload the write started, so the new entity is in
        # place when this one returns; it finds the config unchanged, or tries
        # again a reload that failed.
        try:
            result["reload"] = await client.call_service(
                "automation", "reload", {"id": result["unique_id"]}, answer=True
            )
        except HomeAssistantError as e:
            result["reload_error"] = step_error(e)
            if run_actions:
                result["actions_triggered"] = run_actions = False
    return result, run_actions
