"""Script backups: the stored body, read and written with the client's own
script calls. A bare id is a storage key and is read as nothing else, as a
scene's is (``backup_scenes``)."""

from __future__ import annotations

from typing import Any

from .backup_engine.handlers import DomainHandler
from .client.rest_client import HomeAssistantError


async def _fetch_script(client: Any, entity_id: str) -> Any:
    # A bare id is a storage key: its snapshot holds only the script stored there.
    try:
        if not entity_id.startswith("script."):
            return await client._request("GET", client.config_path("script", entity_id))
        result = await client.get_script_config(entity_id)
    except HomeAssistantError as err:
        if getattr(err, "status_code", None) == 404:
            return None
        raise
    # get_script_config returns a wrapper {"config": <body>, "script_id": ...};
    # the inner body is what upsert_script_config takes.
    return result.get("config", result) if isinstance(result, dict) else result


async def _restore_script(client: Any, entity_id: str, config: Any) -> Any:
    # Resolving a removed bare key could reach the script whose entity is
    # script.<id> and overwrite it.
    key = None if entity_id.startswith("script.") else entity_id
    return await client.upsert_script_config(config, entity_id, resolved_id=key)


HANDLER = DomainHandler("script", _fetch_script, _restore_script)
