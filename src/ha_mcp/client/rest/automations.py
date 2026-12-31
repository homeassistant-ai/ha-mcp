"""Automation configs in Core's config API."""

import logging
import time
from typing import Any

from ..exceptions import (
    HomeAssistantAPIError,
    HomeAssistantCommandError,
    HomeAssistantConnectionError,
    HomeAssistantError,
)
from .transport import RestTransport

logger = logging.getLogger(__name__)


class AutomationsMixin(RestTransport):
    """Reads and writes automation configs."""

    # Automation Configuration Management

    async def _resolve_automation_id(self, identifier: str) -> str:
        """Return the config id of ``identifier`` (an entity_id or a config id).

        An entity_id resolves through the entity registry first, so a disabled
        automation (no state) resolves too; the state's ``id`` attribute is the
        fallback when the registry does not answer with a ``unique_id``.

        Raises:
            HomeAssistantAPIError: 404 if not found; other read failures propagate
        """
        if not identifier.startswith("automation."):
            return identifier
        try:
            entry = await self.run_ws_command(
                {"type": "config/entity_registry/get", "entity_id": identifier},
                expected_error_codes=frozenset({"not_found"}),
            )
        except (HomeAssistantConnectionError, HomeAssistantCommandError) as e:
            logger.debug(f"Registry lookup for {identifier} failed: {e}")
            entry = None
        if unique_id := (entry or {}).get("unique_id"):
            return str(unique_id)
        try:
            state = await self.get_entity_state(identifier)
        except HomeAssistantAPIError as e:
            if e.status_code != 404:  # a failed read is not a missing one
                raise
            raise HomeAssistantAPIError(
                f"Failed to resolve automation {identifier}: {str(e)}",
                status_code=404,
            ) from e
        unique_id = state.get("attributes", {}).get("id")
        if not unique_id:
            raise HomeAssistantAPIError(
                f"Automation {identifier} has no unique_id attribute",
                status_code=404,
            )
        return str(unique_id)

    async def get_automation_config(self, identifier: str) -> dict[str, Any]:
        """Get automation configuration by unique_id or entity_id.

        Args:
            identifier: Either automation entity_id (automation.xxx) or unique_id

        Returns:
            Automation configuration dictionary

        Raises:
            HomeAssistantAPIError: If automation not found or API error
        """
        unique_id = await self._resolve_automation_id(identifier)
        logger.debug(f"Fetching automation config for unique_id: {unique_id}")

        try:
            response = await self._request(
                "GET", self.config_path("automation", unique_id)
            )
            return response
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                raise HomeAssistantAPIError(
                    f"Automation not found: {identifier} (unique_id: {unique_id})",
                    status_code=404,
                ) from e
            raise

    async def upsert_automation_config(
        self,
        config: dict[str, Any],
        identifier: str | None = None,
        *,
        _resolved: bool = False,
        wait_for_entity: bool = False,
    ) -> dict[str, Any]:
        """
        Create new automation or update existing one.

        Args:
            config: Automation configuration dictionary, sent as given
            identifier: Optional automation entity_id or config id (None = create new)
            _resolved: When True, ``identifier`` is already the config id (the
                caller resolved it), so the entity_id lookup is skipped. The
                #1404 config-id mismatch guard below still applies.
            wait_for_entity: Poll for the entity the write registers, as a
                creation does, and report it as ``entity_id``.

        Returns:
            Result with automation unique_id and status

        Raises:
            HomeAssistantAPIError: If configuration invalid or API error
        """
        if identifier is None:
            unique_id = str(int(time.time() * 1000))
        else:
            unique_id = (
                identifier
                if _resolved
                else await self._resolve_automation_id(identifier)
            )

        # Reject mismatch between resolved storage key and inner ``config["id"]``.
        # HA stores by the inner id field even though the URL carries one too —
        # a divergence silently overwrites the automation whose unique_id matches
        # the inner id, while reporting success for the URL target (#1404).
        config_id = config.get("id")
        if config_id is not None and str(config_id) != str(unique_id):
            if identifier is None:
                raise HomeAssistantAPIError(
                    "Cannot create automation with explicit config['id']="
                    f"{config_id!r}: Home Assistant stores by the inner id, "
                    "which would silently overwrite an existing automation. "
                    "Omit 'id' from config to auto-generate, or pass entity_id "
                    "to update an existing automation.",
                    status_code=400,
                )
            raise HomeAssistantAPIError(
                f"Mismatched automation id: the target's config id is "
                f"{unique_id!r}, but config['id']={config_id!r}. "
                "Refusing to write to prevent overwriting the wrong automation. "
                f"Remove 'id' from config or set it to the target's config id "
                f"({unique_id!r}).",
                status_code=400,
            )

        # Core stores by the body's id, so it carries the target's.
        if unique_id and "id" not in config:
            config = {**config, "id": unique_id}

        try:
            response = await self._request(
                "POST", self.config_path("automation", unique_id), json=config
            )

            result: dict[str, Any] = {
                "unique_id": unique_id,
                "entity_id": None,
                "result": response.get("result", "ok"),
            }
            if wait_for_entity:
                result.update(await self._poll_for_automation_entity(unique_id))
            return result
        except HomeAssistantAPIError as e:
            if e.status_code == 400:
                raise HomeAssistantAPIError(
                    f"Invalid automation configuration: {str(e)}",
                    status_code=400,
                    response_data=e.response_data,
                ) from e
            raise

    # Upper bound of the discovery wait, the 6s PR #1384 tuned; it normally
    # resolves in <1s, because ``state_changed`` fires as soon as Core has the
    # new entity.
    POLL_BUDGET_S: float = 6.0

    async def _poll_for_automation_entity(self, unique_id: str) -> dict[str, Any]:
        """What the wait for a newly stored automation's entity found, as fields
        of the write's result: its ``entity_id``; or none, with
        ``entity_not_verified``, and ``entity_check_error`` when the wait got no
        answer. It never raises for that: the automation is stored.

        ``wait_for_automation_entity_by_unique_id`` watches ``state_changed``
        events for ``new_state.attributes.id == unique_id``. See #1152 / #1395.
        """
        # Local import: ``ws_waiters`` imports from ``rest_client`` for
        # the typed-error classes, so a module-level import here would be
        # circular. Mirrors the same pattern in ``_get_waiter_ws_client``.
        from ...tools.ws_waiters import wait_for_automation_entity_by_unique_id

        try:
            entity_id = await wait_for_automation_entity_by_unique_id(
                self, unique_id, timeout=self.POLL_BUDGET_S
            )
        except HomeAssistantError as e:
            # Narrow catch: programming bugs (TypeError/KeyError/etc.) propagate.
            logger.warning(
                f"Failed to discover entity_id for unique_id {unique_id}: {e}",
                exc_info=True,
            )
            return {"entity_not_verified": True, "entity_check_error": e}
        if entity_id is None:
            return {"entity_not_verified": True}
        logger.debug(f"Found actual entity_id for unique_id {unique_id}: {entity_id}")
        return {"entity_id": entity_id}

    async def delete_automation_config(self, identifier: str) -> dict[str, Any]:
        """
        Delete automation configuration by entity_id or unique_id.

        Args:
            identifier: Either automation entity_id (automation.xxx) or unique_id

        Returns:
            Deletion result

        Raises:
            HomeAssistantAPIError: If automation not found or API error
        """
        unique_id = await self._resolve_automation_id(identifier)
        logger.debug(f"Deleting automation config for unique_id: {unique_id}")

        try:
            response = await self._request(
                "DELETE", self.config_path("automation", unique_id)
            )
            return {
                "identifier": identifier,
                "unique_id": unique_id,
                "result": response.get("result", "ok"),
                "operation": "deleted",
            }
        except HomeAssistantAPIError as e:
            if e.config_not_found:
                raise HomeAssistantAPIError(
                    f"Automation not found: {identifier} (unique_id: {unique_id})",
                    status_code=404,
                ) from e
            raise
