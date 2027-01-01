"""System overview collection for ``ha_get_overview``.

The input container, the field partitions and the collection methods.
"""

import logging
from dataclasses import dataclass
from typing import Any, cast

from ...client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantError,
)
from ...client.websocket_client import get_websocket_client
from ...core_floor import core_floor_warning
from ...visibility.gate import component_visibility_state
from ...visibility.resolver import VISIBILITY_UNLOADED_WARNING
from ..component_advice import component_unusable_warning
from ..component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from ..core_contract import overview_insights
from ..helpers import exception_to_structured_error, read_or_warn
from ..no_component import no_component_only
from ..response_helpers import warn_ignored
from ..system_health_sections import add_repair_data
from ..util_helpers import (
    core_config,
    core_repairs,
    frozen_repairs,
    merge_visibility_warnings,
)
from .base import SearchToolsBase

__all__ = [
    "OVERVIEW_INDEPENDENT_FIELDS",
    "OverviewMixin",
    "_OverviewInputs",
    "logger",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _OverviewInputs:
    """Resolved ``ha_get_overview`` inputs threaded to the routing/assembly.

    All of them stay server-side: the component's raw slices do not depend on them.
    """

    detail_level: str
    max_entities_per_domain: int | None
    include_state: bool | None
    include_entity_id: bool | None
    domains_filter: list[str] | None
    limit: int | None
    offset: int
    include_notifications: bool
    include_dismissed_repairs: bool
    # The fields= keys; None when the whole overview is asked for.
    requested_fields: frozenset[str] | None = None


# The keys of the reply that need no entity read: a call for these alone skips it.
OVERVIEW_INDEPENDENT_FIELDS = frozenset(
    {
        "success",
        "system_info",
        "notification_count",
        "notifications",
        "repair_count",
        "dismissed_repair_count",
        "repairs",
        "repairs_error",
        "ai_insights",
        "home_summaries",
        "tool_discovery",
        "settings_url",
        "settings_url_hint",
        "read_only_mode",
        "read_only_mode_hint",
        "ha_mcp_update",
        "mcp_client",
    }
)


_OVERVIEW_NOTIFICATION_FIELDS = frozenset({"notification_count", "notifications"})
_NOTIFICATIONS_OFF = "include_notifications is false"


_OVERVIEW_INSIGHT_FIELDS = frozenset({"ai_insights", "home_summaries"})


_OVERVIEW_REPAIR_FIELDS = frozenset(
    {
        "repair_count",
        "dismissed_repair_count",
        "repairs",
        "repairs_error",
    }
)


def _build_overview_slices(result: dict[str, Any]) -> dict[str, Any]:
    """The component's slices ``get_system_overview`` reads."""
    return {
        key: result[key]
        for key in ("states", "services", "area_registry", "entity_registry")
    }


class OverviewMixin(SearchToolsBase):
    """Collects and assembles the ``ha_get_overview`` response."""

    async def _collect_independent_overview(
        self,
        *,
        requested_fields: set[str],
        detail_level: str,
        max_entities_per_domain: int | None,
        domains_filter: list[str] | None,
        include_notifications: bool,
        include_dismissed_repairs: bool,
    ) -> dict[str, Any]:
        """Collect requested independent sections with full-path error semantics."""
        result: dict[str, Any] = {"success": True}
        try:
            if "system_info" in requested_fields:
                await self._fetch_system_info(
                    result, detail_level, with_core_config=True
                )
            if named := requested_fields & _OVERVIEW_NOTIFICATION_FIELDS:
                if include_notifications:
                    await self._fetch_notifications(result)
                else:
                    warn_ignored(result, sorted(named), _NOTIFICATIONS_OFF)
            if requested_fields & _OVERVIEW_REPAIR_FIELDS:
                await self._fetch_repairs(result, include_dismissed_repairs)
            if requested_fields & _OVERVIEW_INSIGHT_FIELDS:
                await self._fetch_insights(
                    result, detail_level, max_entities_per_domain, domains_filter
                )
        except HomeAssistantError as exc:
            exception_to_structured_error(exc)
        return result

    async def _fetch_system_info(
        self, result: dict[str, Any], detail_level: str, *, with_core_config: bool
    ) -> None:
        """Populate result['system_info'] from Core's ``get_config``, warning on failure.

        Core's fields pass through; ``components`` is the list only at
        ``detail_level="full"`` and ``components_loaded`` counts it at every level.
        ``with_core_config`` adds, through the component, what Core's own
        ``config__get_core_config`` answers beside them: the internal and
        external URL Home Assistant uses; without a component a warning says
        they are missing. What Core raises, or a read that gets no answer, is
        a warning; a component that fails and a rejected token are raised.
        """
        warnings: list[str] = []
        core: dict[str, Any] | None = {}
        if with_core_config:
            core = await read_or_warn(
                core_config(self._client),
                {},
                warnings,
                "the URLs Home Assistant uses",
            )
            if core is None:
                warnings.append(
                    component_unusable_warning(
                        await get_component_caps(self._client),
                        "system_info does not name the URLs Home Assistant uses",
                    )
                )
        config = await read_or_warn(
            self._client.get_config(), None, warnings, "system_info"
        )
        if config is not None:
            system_info: dict[str, Any] = {"base_url": self._client.base_url, **config}
            components = system_info.pop("components", None) or []
            system_info["components_loaded"] = len(components)
            if detail_level == "full":
                system_info["components"] = components
            for key, value in (core or {}).items():
                system_info.setdefault(key, value)
            result["system_info"] = system_info
            if floor_warning := core_floor_warning(config.get("version")):
                warnings.append(floor_warning)
        if "system_summary" in result:
            version = config.get("version") if config else None
            result["system_summary"]["version"] = version or "unknown"
        if warnings:
            result.setdefault("warnings", []).extend(warnings)

    async def _fetch_insights(
        self,
        result: dict[str, Any],
        detail_level: str,
        max_entities_per_domain: int | None,
        domains_filter: list[str] | None,
    ) -> None:
        """Attach ``ai_insights`` and ``home_summaries``, the installed frontend's
        own rules run by the component on the entities the visibility filter
        leaves. Without a component, or with a frontend that lacks the rules, a
        warning says so; a component that fails is the tool's error. Each
        summary's ``entity_ids`` stop at the overview's per-domain entity cap;
        ``count`` counts them all. ``domains_filter`` narrows ``ai_insights``
        only: a summary can span several domains. A warning the overview already
        gave is not repeated."""
        warnings: list[str] = []
        active, visibility, _ = await component_visibility_state()
        if active and visibility is None:
            warnings.append(VISIBILITY_UNLOADED_WARNING)
        listing = await overview_insights(self._client, visibility if active else None)
        warnings.extend(listing.get("warnings", []))
        if listing["status"] == "available":
            cap = self._smart_tools._resolve_overview_display_opts(
                detail_level, max_entities_per_domain, None, None
            )[0]
            wanted = {d.strip().lower() for d in domains_filter or []}
            result["ai_insights"] = {
                key: [d for d in domains if not wanted or d in wanted]
                for key, domains in listing["ai_insights"].items()
            }
            result["home_summaries"] = {
                summary: {"count": len(ids), "entity_ids": ids[:cap] if cap else ids}
                for summary, ids in listing["home_summaries"].items()
            }
        else:
            warnings.append(listing["reason"])
        given = result.get("warnings", [])
        merge_visibility_warnings(result, [w for w in warnings if w not in given])

    async def _fetch_notifications(self, result: dict[str, Any]) -> None:
        """Attach Core's ``persistent_notification/get`` rows. A failed read warns
        and leaves the keys off: a zero would read as "none pending" (#1947)."""
        warnings: list[str] = []
        notifications: list[dict[str, Any]] | None = await read_or_warn(
            self._client.run_ws_command({"type": "persistent_notification/get"}),
            None,
            warnings,
            "notifications",
        )
        if notifications is not None:
            result["notification_count"] = len(notifications)
            result["notifications"] = notifications
        if warnings:
            result.setdefault("warnings", []).extend(warnings)

    async def _fetch_repairs(
        self, result: dict[str, Any], include_dismissed: bool
    ) -> None:
        """Attach Core's repairs, recording a failed read in repairs_error.

        With the component they are Core's own ``repairs__get_issues`` answer,
        whole: Core leaves the dismissed ("ignored") ones out unless asked for
        and translates each title and description; each also gets the ``data``
        the Repairs page reads, among it a statistics repair's issue type and,
        for a changed unit, both units. Without it, a frozen route, they are
        Core's ``repairs/list_issues`` rows without the texts and a warning
        says so; the dismissed ones are left out unless asked for, as
        on the Repairs page, and ``dismissed_repair_count`` counts them. A
        failed ``core_repairs`` call is the tool's error instead, as for the
        whole overview, so it stays outside the error handling.
        """
        result["repair_count"] = 0
        result["repairs"] = []
        reply = await core_repairs(self._client, include_ignored=include_dismissed)
        if reply is not None:
            if "error" in reply:
                logger.warning("Core's repairs__get_issues raised: %s", reply["error"])
                result["repairs_error"] = f"Could not fetch repairs: {reply['error']}"
            else:
                result["repairs"] = reply["issues"]
                result["repair_count"] = len(result["repairs"])
                ws = await get_websocket_client(
                    url=self._client.base_url,
                    token=self._client.token,
                    verify_ssl=getattr(self._client, "verify_ssl", None),
                )
                if unread := await add_repair_data(ws, result["repairs"]):
                    result.setdefault("warnings", []).extend(unread)
            return
        try:
            listed = await self._client.run_ws_command({"type": "repairs/list_issues"})
            issues, dismissed_count, warnings = await frozen_repairs(
                self._client,
                listed.get("issues", []),
                include_dismissed=include_dismissed,
            )
            result["repair_count"] = len(issues)
            if dismissed_count:
                result["dismissed_repair_count"] = dismissed_count
            result["repairs"] = issues
            if warnings:
                result.setdefault("warnings", []).extend(warnings)
        except HomeAssistantCommandError as e:
            logger.warning("Core refused repairs/list_issues: %s", e)
            result["repairs_error"] = (
                f"Could not fetch repairs: {e} (Core code: {e.code or 'none'})"
            )
        except Exception as e:
            logger.warning("Failed to fetch repairs for overview: %s", e, exc_info=True)
            result["repairs_error"] = f"Could not fetch repairs: {e}"

    async def _collect_overview(self, inputs: _OverviewInputs) -> dict[str, Any]:
        """Assemble the HA-sourced overview, preferring the in-process component.

        The component's ``ha_mcp_tools/overview`` returns states, service names
        and the entity and area registries in one WebSocket round-trip, its
        entity rows carrying the area Core resolves. Without the component the
        same assembly runs over Core's own reads. Entity visibility is applied in
        ``get_system_overview`` on both routes. The server-side-only fields and
        the ``fields=`` projection are applied by ``ha_get_overview`` after this.
        """
        result: dict[str, Any] | None = None
        try:
            if component_supports(await get_component_caps(self._client)):
                result = await self._overview_via_component(inputs)
            if result is None:
                result = await self._legacy_overview(inputs)
        except HomeAssistantError as exc:
            exception_to_structured_error(exc)
        return result

    @no_component_only
    async def _legacy_overview(self, inputs: _OverviewInputs) -> dict[str, Any]:
        """The overview from Core's REST and WebSocket reads."""
        return await self._assemble_overview(inputs, None)

    async def _overview_via_component(
        self, inputs: _OverviewInputs
    ) -> dict[str, Any] | None:
        """Serve the overview from the component's slices.

        A command error, a timeout and a lost connection are the tool's error
        (``component_failed``, which logs it). Only with ``legacy_component_fallback``
        on does it return ``None``, and the caller runs the legacy overview.
        ``unknown_command`` (the component changed mid-session) also drops the
        cached handshake.
        """
        try:
            raw = await self._send_component_overview()
        except Exception as exc:  # noqa: BLE001
            if is_unknown_command(exc):
                invalidate_caps(self._client)
            component_failed("ha_mcp_tools/overview", repr(exc), exc)
            return None
        return await self._assemble_overview(
            inputs, _build_overview_slices(raw["result"])
        )

    async def _send_component_overview(self) -> dict[str, Any]:
        """Send one ``ha_mcp_tools/overview`` command over the per-client WebSocket."""
        ws = await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )
        return await ws.send_command("ha_mcp_tools/overview")

    async def _assemble_overview(
        self, inputs: _OverviewInputs, prefetched: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Assemble the overview from the component's slices or Core's own reads.

        ``prefetched`` is the component's slices (``_build_overview_slices``);
        ``None`` fetches the entity data from Core. System info (REST
        ``/api/config``, also the summary's version) and notifications are read
        from Core either way, the repairs through ``core_repairs``. The URLs in
        use (``core_config``), ``ai_insights`` and ``home_summaries``
        (``overview_insights``) need the component. Each is read only when
        ``fields=`` asks for its keys.
        """
        wanted = inputs.requested_fields

        def asked(keys: frozenset[str]) -> bool:
            return wanted is None or not wanted.isdisjoint(keys)

        result = await self._smart_tools.get_system_overview(
            inputs.detail_level,
            inputs.max_entities_per_domain,
            inputs.include_state,
            inputs.include_entity_id,
            domains_filter=inputs.domains_filter,
            limit=inputs.limit,
            offset=inputs.offset,
            prefetched_slices=prefetched,
        )
        result = cast(dict[str, Any], result)
        # Core's config is system_info whole and the summary's version.
        if asked(frozenset({"system_info", "system_summary"})):
            await self._fetch_system_info(
                result,
                inputs.detail_level,
                with_core_config=asked(frozenset({"system_info"})),
            )
        if inputs.include_notifications and asked(_OVERVIEW_NOTIFICATION_FIELDS):
            await self._fetch_notifications(result)
        elif named := _OVERVIEW_NOTIFICATION_FIELDS & (wanted or set()):
            warn_ignored(result, sorted(named), _NOTIFICATIONS_OFF)
        if asked(_OVERVIEW_REPAIR_FIELDS):
            await self._fetch_repairs(result, inputs.include_dismissed_repairs)
        if asked(_OVERVIEW_INSIGHT_FIELDS):
            await self._fetch_insights(
                result,
                inputs.detail_level,
                inputs.max_entities_per_domain,
                inputs.domains_filter,
            )
        return result
