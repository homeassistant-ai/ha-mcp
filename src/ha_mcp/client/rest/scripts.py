"""Script configs in Core's config API."""

import logging
from typing import Any

from ..exceptions import (
    HomeAssistantAPIError,
)
from .transport import RestTransport

logger = logging.getLogger(__name__)


class ScriptsMixin(RestTransport):
    """Reads and writes script configs."""

    async def _resolve_script_id(self, identifier: str) -> str:
        """Resolve a script identifier to its storage key.

        A UI rename changes the entity_id but keeps the storage key, which the
        registry holds as the entity's ``unique_id``. ``script.<x>`` names that
        entity, or key ``<x>`` when the registry names none; a failed lookup of
        it raises (:meth:`_registry_entry`). A bare id that is itself a
        storage key names that script, not another one whose entity is
        ``script.<id>``: the config is read when the registry key of
        ``script.<id>`` differs from the bare id, and a failure of that read
        other than a 404 propagates.
        """
        bare_id = identifier.removeprefix("script.")
        unique_id = (await self._registry_entry("script", identifier) or {}).get(
            "unique_id"
        )
        qualified = identifier != bare_id
        # Another key only from script.<bare_id>'s entry: the script tools'
        # entity_registration.script_entity_id and post_write_entity rely on it.
        if unique_id and (
            qualified
            or unique_id == bare_id
            or not await self._config_exists("script", bare_id)
        ):
            return str(unique_id)
        return bare_id

    async def get_script_config(
        self, script_id: str, resolved_id: str | None = None
    ) -> dict[str, Any]:
        """A script's config by script_id; ``resolved_id`` is a known key."""
        resolved_id = resolved_id or await self._resolve_script_id(script_id)
        try:
            endpoint = self.config_path("script", resolved_id)
            response = await self._request("GET", endpoint)

            return {"success": True, "script_id": resolved_id, "config": response}
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                msg = f"Script not found: {script_id}"
                if resolved_id != script_id:
                    msg += f" (resolved storage key: {resolved_id})"
                raise HomeAssistantAPIError(msg, status_code=404) from e
            raise
        except Exception as e:
            logger.error(f"Failed to get script config for {script_id}: {e}")
            raise

    async def upsert_script_config(
        self,
        config: dict[str, Any],
        script_id: str,
        *,
        resolved_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update Home Assistant script configuration.

        ``resolved_id``, when provided, is the storage key written under,
        unresolved: a key the caller resolved with :meth:`_resolve_script_id`,
        or a bare key that must not be resolved (a backup restore). ``script_id`` stays the
        CALLER's identifier and is used only to default a missing ``alias`` — a
        renamed script (whose storage key differs from the entity slug the
        caller passed) keeps its caller-facing name rather than resetting the
        user-visible alias to the stale storage key (#1935).
        """
        write_id = (
            resolved_id
            if resolved_id is not None
            else await self._resolve_script_id(script_id)
        )
        try:
            endpoint = self.config_path("script", write_id)

            # Default a missing alias from the CALLER's ``script_id`` (not
            # ``write_id``) so a renamed script's user-visible name is preserved
            # instead of being reset to the storage key.
            if "alias" not in config:
                config["alias"] = script_id.removeprefix("script.")

            response = await self._request("POST", endpoint, json=config)

            return {
                "success": True,
                "script_id": write_id,
                "result": response.get("result", "ok"),
            }
        except Exception as e:
            logger.error(f"Failed to upsert script config for {script_id}: {e}")
            raise

    async def delete_script_config(self, script_id: str) -> dict[str, Any]:
        """A bare id is deleted under that key unresolved; script.<x> resolves."""
        bare = not script_id.startswith("script.")
        resolved_id = script_id if bare else await self._resolve_script_id(script_id)
        try:
            endpoint = self.config_path("script", resolved_id)
            response = await self._request("DELETE", endpoint)

            return {
                "success": True,
                "script_id": resolved_id,
                "result": response.get("result", "ok"),
                "operation": "deleted",
            }
        except HomeAssistantAPIError as e:
            if e.config_not_found:
                msg = f"Script not found: {script_id}"
                if resolved_id != script_id:
                    msg += f" (resolved storage key: {resolved_id})"
                raise HomeAssistantAPIError(msg, status_code=404) from e
            raise
