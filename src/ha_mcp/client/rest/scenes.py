"""Scene configs in Core's config API, and resolving a scene to its storage key."""

import logging
from dataclasses import dataclass
from typing import Any, NoReturn

from ..exceptions import (
    HomeAssistantAPIError,
    SceneIdNotAnEntityError,
)
from .transport import RestTransport

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SceneResolution:
    """Outcome of resolving a scene identifier via the entity registry.

    ``registry_hit``: the storage key came from the registry entry of the scene's
    own entity, so the entity EXISTS (a bare id that won as a storage key carries
    False). It tells a missing scene from one HA's scene config API cannot edit
    (a Hue/vendor or raw-YAML scene: both 404 on ``config/scene/config/{id}``,
    which reads only ``scenes.yaml``, #1971). ``platform``, the entry's
    integration domain, only enriches messages: a raw-YAML scene is
    ``"homeassistant"`` yet still 404s. ``entity_id``: the entity the component's
    ``entity_lookup`` named (None on the registry path); ``disabled``: whether
    it is disabled; ``leftover``: the component named only entries Core no
    longer loads, ``scene.<id>`` among them (a removed YAML scene);
    ``id_unchecked``: a bare id that fell back to itself, no component answer
    checking it (none, no reply, no ``loaded``).
    """

    storage_key: str
    registry_hit: bool
    platform: str | None
    entity_id: str | None = None
    disabled: bool = False
    leftover: bool = False
    id_unchecked: bool = False


class SceneStorageConfigNotFoundError(HomeAssistantAPIError):
    """A scene entity resolved in the registry, but ``config/scene/config/{id}``
    (backed by ``scenes.yaml``) has no matching entry.

    The entity EXISTS (``disabled``: only as a registry entry); it is simply not
    an editable Home Assistant storage scene (Hue/vendor or raw-YAML). Raised instead of a bare 404 so the
    tools layer can surface ``CONFIG_NOT_FOUND`` rather than the misleading
    ``ENTITY_NOT_FOUND``/``RESOURCE_NOT_FOUND`` (issue #1971). Subclasses
    ``HomeAssistantAPIError`` so existing ``except HomeAssistantAPIError`` sites
    keep treating it as the 404 it is.
    """

    def __init__(
        self,
        scene_id: str,
        *,
        platform: str | None = None,
        storage_key: str | None = None,
        disabled: bool = False,
    ):
        self.scene_id = scene_id
        self.platform = platform
        self.storage_key = storage_key
        self.disabled = disabled
        msg = f"Scene not found in editable storage: {scene_id}"
        if storage_key and storage_key != scene_id:
            msg += f" (resolved storage key: {storage_key})"
        super().__init__(msg, status_code=404)


class ScenesMixin(RestTransport):
    """Reads and writes scene configs."""

    async def _resolve_scene(self, identifier: str) -> SceneResolution:
        """Resolve a scene identifier to its storage key AND registry metadata.

        Backs :meth:`resolve_scene_id`. With the component, a bare id first
        names the scene Core registered under it, loaded or disabled, wherever
        its YAML defines it; an entry Core no longer loads (a removed YAML
        scene) names nothing. Then a bare id that is a storage key wins over
        another scene whose entity is ``scene.<id>``, else names that scene;
        ``scene.<id>`` raises SceneIdNotAnEntityError when no such entity exists
        but key ``<id>`` holds a scene. Otherwise the registry decides; a
        failed registry or config read raises.
        """
        # Local import: component_config_reads imports this module.
        from ...tools.component_config_reads import scenes_with_id

        bare_id = identifier.removeprefix("scene.")
        qualified = identifier != bare_id
        rows = None if qualified else await scenes_with_id(self, bare_id)
        for row in rows or []:
            disabled = bool(row.get("disabled_by"))
            if row["loaded"] or disabled:
                return SceneResolution(
                    bare_id, True, "homeassistant", row["entity_id"], disabled
                )
        own = f"scene.{bare_id}".lower()  # Core keeps entity_ids lowercase
        if any(row["entity_id"] == own for row in rows or []):
            return SceneResolution(bare_id, False, None, leftover=True)
        entry = await self._registry_entry("scene", identifier)
        unchecked = not qualified and rows is None
        fallback = SceneResolution(bare_id, False, None, id_unchecked=unchecked)
        if entry and entry.get("unique_id"):
            key, platform = str(entry["unique_id"]), entry.get("platform")
            disabled = bool(entry.get("disabled_by"))
            registered = SceneResolution(key, True, platform, disabled=disabled)
            if qualified or key == bare_id:
                return registered
            stored = await self._config_exists("scene", bare_id)
            return fallback if stored else registered
        if qualified and entry is None and await self._config_exists("scene", bare_id):
            raise SceneIdNotAnEntityError(identifier, bare_id)
        return fallback

    async def resolve_scene_id(self, identifier: str) -> str:
        """
        Resolve a scene identifier to its storage key (:meth:`_resolve_scene`).

        Scenes may be renamed in the HA UI, changing the entity_id but keeping
        the original storage key; the registry also holds a scene that has no
        state (a disabled one). Thin wrapper for callers that only need the
        key (e.g. the write path); the read/delete paths use the richer
        :class:`SceneResolution` directly.

        Args:
            identifier: Scene ID (with or without ``scene.`` prefix)

        Returns:
            The storage key for the configuration API
        """
        return (await self._resolve_scene(identifier)).storage_key

    async def _scene_state_exists(self, storage_key: str) -> bool:
        """Whether ``scene.<storage_key>`` has a state: an ``id``-less YAML scene
        has one but no registry entry (#1971). A 404 is False; another failure
        raises."""
        try:
            await self.get_entity_state(f"scene.{storage_key}")
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                return False
            raise
        return True

    async def _raise_scene_config_404(
        self,
        scene_id: str,
        resolved_id: str,
        resolution: SceneResolution | None,
    ) -> NoReturn:
        """Translate a scene config-API 404 into the right exception.

        A ``registry_hit``, or a state (:meth:`_scene_state_exists`) on a miss
        that is no ``leftover``, is a scene without editable storage config
        (:class:`SceneStorageConfigNotFoundError`, issue #1971); else the 404 is
        a missing scene. ``resolution`` None (the ``_resolved`` re-fetch) skips
        the state check: a 404 there is a disappearance.
        """
        if resolution is not None:
            if resolution.registry_hit:
                raise SceneStorageConfigNotFoundError(
                    resolution.entity_id or scene_id,
                    platform=resolution.platform,
                    storage_key=resolved_id,
                    disabled=resolution.disabled,
                )
            if not resolution.leftover and await self._scene_state_exists(resolved_id):
                raise SceneStorageConfigNotFoundError(
                    scene_id, platform=None, storage_key=resolved_id
                )
        msg = f"Scene not found: {scene_id}"
        if resolved_id != scene_id:
            msg += f" (resolved storage key: {resolved_id})"
        raise HomeAssistantAPIError(msg, status_code=404)

    async def get_scene_config(
        self,
        scene_id: str,
        *,
        _resolved: bool = False,
        resolution: SceneResolution | None = None,
    ) -> dict[str, Any]:
        """Get Home Assistant scene configuration by scene_id.

        ``resolution`` lets a caller that already ran :meth:`_resolve_scene` pass
        the full outcome through: the endpoint uses its ``storage_key`` and its
        ``registry_hit``/``platform`` drive the config-404 classification (issue
        #1971) with no extra lookup. It takes precedence over ``_resolved``.

        ``_resolved=True`` signals ``scene_id`` is already the resolved storage
        key (the caller ran :meth:`resolve_scene_id`), skipping the redundant
        registry lookup. ``resolve_scene_id`` is idempotent, so the result is
        identical either way. This fast path is the internal re-fetch of an
        already-resolved scene (its sole caller is the post-write re-fetch), where
        a subsequent 404 is a genuine disappearance, not the not-storage-scene
        case; the ``registry_hit``/``platform`` signals a config 404 needs are
        deliberately unavailable there.
        """
        if resolution is not None:
            resolved_id = resolution.storage_key
        elif _resolved:
            resolved_id = scene_id
        else:
            resolution = await self._resolve_scene(scene_id)
            resolved_id = resolution.storage_key
        try:
            endpoint = self.config_path("scene", resolved_id)
            response = await self._request("GET", endpoint)

            return {"success": True, "scene_id": resolved_id, "config": response}
        except HomeAssistantAPIError as e:
            if e.status_code == 404:
                await self._raise_scene_config_404(scene_id, resolved_id, resolution)
            raise
        except Exception as e:
            logger.error(f"Failed to get scene config for {scene_id}: {e}")
            raise

    async def upsert_scene_config(
        self,
        config: dict[str, Any],
        scene_id: str,
        *,
        resolved_id: str | None = None,
    ) -> dict[str, Any]:
        """Create or update Home Assistant scene configuration.

        ``resolved_id``, when provided, is the already-resolved storage key used
        as the write target (the caller ran :meth:`resolve_scene_id`), skipping
        the redundant registry lookup. ``scene_id`` stays the CALLER's identifier
        and is used only to default a missing ``name`` — a renamed scene (whose
        storage key differs from the slug the caller passed) keeps its
        caller-facing name rather than resetting to the stale storage key
        (#1935, mirrors the script fix).
        """
        write_id = (
            resolved_id
            if resolved_id is not None
            else await self.resolve_scene_id(scene_id)
        )
        try:
            endpoint = self.config_path("scene", write_id)

            # Default a name when missing from the CALLER's ``scene_id`` (not
            # ``write_id``) — mirrors the script upsert behaviour so a bare
            # config dict is acceptable, without resetting a renamed scene's
            # name to the storage key. Strip the ``scene.`` prefix: a caller may
            # pass the entity_id form (``resolve_scene_id`` accepts it), and HA
            # derives the entity_id from the name slug — persisting the prefixed
            # form would rename the scene and change its entity_id on a plain update.
            if "name" not in config:
                config["name"] = scene_id.removeprefix("scene.")

            response = await self._request("POST", endpoint, json=config)

            # Issue #1168 R3 blocker 4: HA's POST /config/scene/config/<id>
            # returns the same ``"ok"`` for both create and update — the
            # previous ``"created" if "ok" else "updated"`` heuristic was a
            # tautology that always reported "created". Drop the field
            # rather than ship a misleading signal; callers tracking write
            # activity should diff before/after via ``ha_config_get_scene``.
            return {
                "success": True,
                "scene_id": write_id,
                "result": response.get("result", "ok"),
            }
        except Exception as e:
            logger.error(f"Failed to upsert scene config for {scene_id}: {e}")
            raise

    async def delete_scene_config(
        self,
        scene_id: str,
        *,
        resolution: SceneResolution | None = None,
    ) -> dict[str, Any]:
        """Delete Home Assistant scene configuration.

        ``resolution`` lets a caller that already ran :meth:`_resolve_scene` pass
        the full outcome through - the endpoint uses its ``storage_key`` while
        ``scene_id`` stays the caller's slug for messages, and its ``registry_hit``
        drives the config-404 classification (issue #1971) with no extra lookup.
        Otherwise the id is resolved here: a bare id can reach another key, which
        ``ha_config_remove_scene`` refuses before it calls.
        """
        if resolution is not None:
            resolved_id = resolution.storage_key
        else:
            resolution = await self._resolve_scene(scene_id)
            resolved_id = resolution.storage_key
        try:
            endpoint = self.config_path("scene", resolved_id)
            response = await self._request("DELETE", endpoint)

            return {
                "success": True,
                "scene_id": resolved_id,
                "result": response.get("result", "ok"),
                "operation": "deleted",
            }
        except HomeAssistantAPIError as e:
            if e.config_not_found:
                await self._raise_scene_config_404(scene_id, resolved_id, resolution)
            raise
