"""Automation backups: the stored body, read and written with the client's own
automation calls.

A snapshot is filed under the id the tool call named, often the entity_id. That
id names nothing once the automation is deleted or renamed; the config id in
the snapshot (``id``) does not change, so a restore writes to it.
"""

from __future__ import annotations

from typing import Any

from .backup_engine.handlers import DomainHandler
from .backup_snapshot_identity import config_id
from .client.rest_client import HomeAssistantError


async def _fetch_automation(client: Any, entity_id: str) -> Any:
    """Fetch the stored body verbatim."""
    try:
        return await client.get_automation_config(entity_id)
    except HomeAssistantError as err:
        if getattr(err, "status_code", None) == 404:
            return None
        raise


async def _restore_automation(client: Any, entity_id: str, config: Any) -> Any:
    key = config_id(config)
    return await client.upsert_automation_config(
        config, identifier=key or entity_id, _resolved=key is not None
    )


async def _current_target(client: Any, entity_id: str, config: Any) -> str | None:
    """The snapshot's own id while it names an automation, else its config id;
    None once no automation is stored under that either."""
    try:
        await client._resolve_automation_id(entity_id)
    except HomeAssistantError as err:
        if getattr(err, "status_code", None) != 404:
            raise
        key = config_id(config)
        if key is None:
            return entity_id
        return key if await client._config_exists("automation", key) else None
    return entity_id


HANDLER = DomainHandler(
    "automation",
    _fetch_automation,
    _restore_automation,
    safety_target=_current_target,
    live_target=_current_target,
)
