"""Automation backups: the stored body, read and written with the client's own
automation calls, which resolve an entity_id as ``ha_config_set_automation``
does."""

from __future__ import annotations

from typing import Any

from .backup_engine.handlers import DomainHandler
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
    return await client.upsert_automation_config(config, identifier=entity_id)


HANDLER = DomainHandler("automation", _fetch_automation, _restore_automation)
