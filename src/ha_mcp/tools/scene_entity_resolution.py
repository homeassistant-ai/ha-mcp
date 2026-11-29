"""Scene entity-id resolution for the scene config tools."""

import asyncio
import logging
from typing import Any

from ..client.rest_client import HomeAssistantAPIError, HomeAssistantConnectionError
from .component_config_reads import fetch_entity_lookup_via_component

logger = logging.getLogger(__name__)


class SceneEntityResolutionMixin:
    """Resolve a scene's storage key to its entity_id through the component or registry."""

    _client: Any

    # Short retry retained for config reads and removals; post-write polling
    # and a standalone activation have their own deadline in entity_registration.
    RESOLVE_RETRY_DELAY = 0.2

    @staticmethod
    def _first_scene_entity_id(matches: list[dict[str, Any]]) -> str | None:
        """First ``scene.``-domain ``entity_id`` in a component match list, else None."""
        for match in matches:
            entity_id = match.get("entity_id") or ""
            if entity_id.startswith("scene."):
                return entity_id
        return None

    async def _resolve_scene_entity_id(
        self, scene_id: str, *, allow_component: bool = False
    ) -> str:
        """Resolve the entity ID for config reads and removals, with one retry.

        HA derives scene entity IDs from the name; the storage key remains
        the registry unique_id. Match that key instead of assuming the slug.
        Accept either a bare key or a key prefixed with ``scene.``.

        Only removals enable ``allow_component``; config reads list the
        registry here (a bare id's resolution may already have asked the
        component's ``entity_lookup``). An empty
        component result is rechecked once; component unavailability falls
        through to the registry list.

        Post-write waits, categories and activation use
        ``entity_registration.post_write_entity``, and a standalone activation
        ``entity_registration.scene_entity_to_activate``: their registration
        window requires deadline-based polling (#2426).
        """
        scene_id = scene_id.removeprefix("scene.")
        if allow_component:
            resolved = await self._resolve_scene_via_component(scene_id)
            if resolved is not None:
                return resolved
        return await self._resolve_scene_via_registry(scene_id)

    async def _resolve_scene_via_component(self, scene_id: str) -> str | None:
        """Resolve a scene ``entity_id`` through the in-process component.

        Returns the resolved ``entity_id`` (or the naive ``scene.{scene_id}``
        guess when the component authoritatively reports the scene still absent
        after a settle). Returns ``None`` when the component is unavailable or
        non-authoritative (capability miss, or the recheck went
        unavailable/errored mid-retry), so the caller falls through to the
        legacy registry list+retry path. ``scene_id`` must already have its
        ``scene.`` prefix stripped.
        """
        matches = await fetch_entity_lookup_via_component(
            self._client, scene_id, domain="scene"
        )
        if matches is None:
            return None
        # Component answered authoritatively. A hit returns at once — the
        # in-process registry read needs no settle. An EMPTY result right
        # after an upsert can be HA's async entity-registration lag
        # (#1168), not a true absence, so recheck ONCE after the same
        # short delay the legacy path uses before the naive fallback.
        entity_id = self._first_scene_entity_id(matches)
        if entity_id is not None:
            return entity_id
        await asyncio.sleep(self.RESOLVE_RETRY_DELAY)
        recheck = await fetch_entity_lookup_via_component(
            self._client, scene_id, domain="scene"
        )
        if recheck is None:
            # recheck is None: the component went unavailable/errored/downgraded
            # mid-retry, so the first empty read is NOT authoritative. Fall
            # through to the legacy list+retry path (its own retry absorbs the
            # same registration lag) instead of guessing.
            return None
        # Authoritative recheck: a hit is returned; a genuine empty
        # (still absent after the settle) falls to the naive guess.
        entity_id = self._first_scene_entity_id(recheck)
        if entity_id is not None:
            return entity_id
        return f"scene.{scene_id}"

    async def _resolve_scene_via_registry(self, scene_id: str) -> str:
        """Resolve a scene ``entity_id`` via the entity-registry list.

        Legacy path used by ``_resolve_scene_entity_id`` when the component is
        unavailable or non-authoritative: lists the registry with one
        registration-lag retry, falling back to the naive ``scene.{scene_id}``.
        ``scene_id`` must already have its ``scene.`` prefix stripped.
        """
        retried = False
        for attempt in range(2):
            try:
                result = await self._client.send_websocket_message(
                    {"type": "config/entity_registry/list"}
                )
                if result.get("success") is not False:
                    for entry in result.get("result") or []:
                        entity_id = entry.get("entity_id") or ""
                        if entry.get("unique_id") == scene_id and entity_id.startswith(
                            "scene."
                        ):
                            return entity_id
            except TimeoutError, HomeAssistantAPIError, HomeAssistantConnectionError:
                # Programming bugs (AttributeError, KeyError, …) propagate; only
                # genuine HA-API failures fall through to the naive form so the
                # caller still gets a best-effort entity_id rather than a 500.
                logger.warning(
                    f"Entity registry resolve failed for scene_id={scene_id}, "
                    f"falling back to scene.{scene_id}",
                    exc_info=True,
                )
                # API failure is sticky — retrying won't change a 500 / auth
                # error. Bail to the naive form immediately.
                break
            if attempt == 0:
                # Registry list succeeded but no row matched. On a freshly-
                # upserted scene the registry index lags the storage write —
                # one short retry catches the common case before falling
                # back to the naive entity_id.
                await asyncio.sleep(self.RESOLVE_RETRY_DELAY)
                retried = True
        # Issue #1168 R5 blocker 13 (refined per R6 blocker 19): only log on
        # the genuine exhausted-retry exit (both list calls succeeded, neither
        # matched). The first-pass-success path also falls through here on the
        # legitimate "registry caught up before retry" case, but that path
        # never sets ``retried``; gating on it stops the phantom-noise.
        if retried:
            logger.debug(
                f"_resolve_scene_entity_id: registry retry exhausted for "
                f"scene_id={scene_id!r}, falling back to scene.{scene_id}"
            )
        return f"scene.{scene_id}"
