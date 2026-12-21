"""System overview collection for ``ha_get_overview``.

The input container, the field partitions and the collection methods.
"""

import logging
from dataclasses import dataclass
from typing import Any, cast

from ..._vendor.fastmcp.exceptions import ToolError
from ...client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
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
from ..helpers import core_error_message, extract_tool_error_message, read_or_warn
from ..no_component import no_component_only
from ..util_helpers import (
    core_config,
    core_repairs,
    frozen_repairs,
    merge_visibility_warnings,
)
from .base import SearchToolsBase

__all__ = [
    "OVERVIEW_AVAILABLE_FIELDS",
    "OVERVIEW_ENTITY_FIELDS",
    "OVERVIEW_INDEPENDENT_FIELDS",
    "OverviewMixin",
    "_OverviewInputs",
    "logger",
]

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _OverviewInputs:
    """Resolved ``ha_get_overview`` inputs threaded to the routing/assembly.

    All display params (``detail_level`` … ``offset``) stay server-side; none
    of them reach the component.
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


# These disjoint sets partition every key documented by ha_get_overview's
# fields parameter. Public so the fields-docstring drift test can check that
# partition; keep it in sync when the public schema changes.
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


_OVERVIEW_INSIGHT_FIELDS = frozenset({"ai_insights", "home_summaries"})


_OVERVIEW_REPAIR_FIELDS = frozenset(
    {
        "repair_count",
        "dismissed_repair_count",
        "repairs",
        "repairs_error",
    }
)


OVERVIEW_ENTITY_FIELDS = frozenset(
    {
        "system_summary",
        "domain_stats",
        "area_analysis",
        "pagination",
        "partial",
        "warnings",
        "device_types",
        "service_availability",
    }
)


OVERVIEW_AVAILABLE_FIELDS = OVERVIEW_INDEPENDENT_FIELDS | OVERVIEW_ENTITY_FIELDS


def _wrap_registry(slice_value: Any) -> dict[str, Any]:
    """Wrap a bare registry list in the ``{success, result}`` envelope the assembly expects."""
    return {
        "success": True,
        "result": slice_value if isinstance(slice_value, list) else [],
    }


def _build_overview_slices(result: dict[str, Any]) -> dict[str, Any]:
    """The component's slices in the shapes ``get_system_overview`` reads.

    ``states`` and ``services`` stay bare lists; the two registries get the
    ``{success, result}`` envelope ``_extract_registry_list`` and
    ``load_hidden_set`` unwrap.
    """
    return {
        "states": result["states"],
        "services": result["services"],
        "area_registry": _wrap_registry(result["area_registry"]),
        "entity_registry": _wrap_registry(result["entity_registry"]),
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
        if "system_info" in requested_fields:
            await self._fetch_system_info(result, detail_level, with_core_config=True)
        if requested_fields & _OVERVIEW_NOTIFICATION_FIELDS:
            if include_notifications:
                await self._fetch_notifications(result)
            else:
                result.setdefault("warnings", []).append(
                    "notifications omitted: include_notifications=False"
                )
        if requested_fields & _OVERVIEW_REPAIR_FIELDS:
            await self._fetch_repairs(result, include_dismissed_repairs)
        if requested_fields & _OVERVIEW_INSIGHT_FIELDS:
            await self._fetch_insights(
                result, detail_level, max_entities_per_domain, domains_filter
            )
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
        they are missing. A failed ``core_config`` call is the
        tool's error, as for the repairs, so it stays outside the error handling.
        """
        core: dict[str, Any] = {}
        if with_core_config:
            answer = await core_config(self._client)
            if answer is None:
                result.setdefault("warnings", []).append(
                    component_unusable_warning(
                        await get_component_caps(self._client),
                        "system_info does not name the URLs Home Assistant uses",
                    )
                )
            elif "error" in answer:
                result.setdefault("warnings", []).append(
                    "system_info does not name the URLs Home Assistant uses: "
                    f"Core's config__get_core_config raised: {answer['error']}"
                )
            else:
                core = answer
        try:
            config = await self._client.get_config()
            system_info: dict[str, Any] = {"base_url": self._client.base_url, **config}
            components = system_info.pop("components", None) or []
            system_info["components_loaded"] = len(components)
            if detail_level == "full":
                system_info["components"] = components
            for key, value in core.items():
                system_info.setdefault(key, value)
            result["system_info"] = system_info
            if floor_warning := core_floor_warning(config.get("version")):
                result.setdefault("warnings", []).append(floor_warning)
            if "system_summary" in result:
                result["system_summary"]["version"] = config.get("version") or "unknown"
        except Exception as e:
            logger.warning(
                "Failed to fetch system info for overview: %s", e, exc_info=True
            )
            result.setdefault("warnings", []).append(f"system info unavailable: {e}")
            if "system_summary" in result:
                result["system_summary"].setdefault("version", "unknown")

    async def _fetch_insights(
        self,
        result: dict[str, Any],
        detail_level: str,
        max_entities_per_domain: int | None,
        domains_filter: list[str] | None,
    ) -> None:
        """Attach ``ai_insights`` and ``home_summaries``, the installed frontend's
        own rules run by the component on the entities the visibility filter
        leaves; when they cannot be read, a warning says why and the rest of the
        overview stands, as ``include_energy_suggestions`` keeps the energy
        preferences. Each summary's ``entity_ids`` stop at the overview's
        per-domain entity cap; ``count`` counts them all. ``domains_filter``
        narrows ``ai_insights`` only: a summary can span several domains. A
        warning the overview already gave is not repeated."""
        warnings: list[str] = []
        active, visibility, _ = await component_visibility_state()
        if active and visibility is None:
            warnings.append(VISIBILITY_UNLOADED_WARNING)
        try:
            listing = await overview_insights(
                self._client, visibility if active else None
            )
        except ToolError as err:
            logger.warning("Overview insights failed", exc_info=True)
            listing = {
                "status": "unavailable",
                "reason": extract_tool_error_message(err),
            }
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
        """Attach Core's ``persistent_notification/get`` rows, warning on failure."""
        result["notification_count"] = 0
        result["notifications"] = []
        refused: list[str] = []
        try:
            # A refusal warns with Core's code: the pre-seeded zero alone would
            # report "none pending" for a section that never ran.
            notifications = await read_or_warn(
                self._client.run_ws_command({"type": "persistent_notification/get"}),
                [],
                refused,
                "notifications",
            )
            result["notification_count"] = len(notifications)
            result["notifications"] = notifications
        except Exception as e:
            logger.warning(
                "Failed to fetch notifications for overview: %s", e, exc_info=True
            )
            # Leaving the keys off entirely reads as "no notifications", which
            # is a different answer from "could not ask" (#1947).
            result.setdefault("warnings", []).append(f"notifications unavailable: {e}")
        if refused:
            result.setdefault("warnings", []).extend(refused)

    async def _fetch_repairs(
        self, result: dict[str, Any], include_dismissed: bool
    ) -> None:
        """Attach Core's repairs, recording a failed read in repairs_error.

        With the component they are Core's own ``repairs__get_issues`` answer,
        whole: Core leaves the dismissed ("ignored") ones out unless asked for
        and translates each title and description. Without it, a frozen route,
        they are Core's ``repairs/list_issues`` rows without the texts and a
        warning says so; the dismissed ones are left out unless asked for, as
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
                if reply["warnings"]:
                    result.setdefault("warnings", []).extend(reply["warnings"])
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
                f"Could not fetch repairs: {core_error_message(e)} "
                f"(Core code: {e.code or 'none'})"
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
        caps = await get_component_caps(self._client)
        if component_supports(caps, "overview"):
            component_result = await self._overview_via_component(inputs)
            if component_result is not None:
                return component_result
        return await self._legacy_overview(inputs)

    @no_component_only
    async def _legacy_overview(self, inputs: _OverviewInputs) -> dict[str, Any]:
        """The overview from Core's REST and WebSocket reads."""
        return await self._assemble_overview(inputs, None)

    async def _overview_via_component(
        self, inputs: _OverviewInputs
    ) -> dict[str, Any] | None:
        """Serve the overview from the component's slices; ``None`` ⇒ run legacy.

        Error taxonomy (design § 4), mirroring ``_ha_search_via_component``:

        - ``unknown_command`` (the component was downgraded mid-session, so the
          cached positive caps are stale): invalidate the caps and return
          ``None`` so the caller falls back **silently** — an expected,
          non-actionable transition.
        - any other ``HomeAssistantCommandError`` (a component handler bug) or a
          ``HomeAssistantCommandTimeout`` (the component WS overview timed out):
          serve the correct result from the legacy path, append a ``warnings[]``
          entry, and ``log.warning`` — correct results now, breakage visible.
        - ``HomeAssistantConnectionError`` (pooled-WS drop or a failed (re)connect
          in ``get_websocket_client()``): served the same way — the legacy
          overview reads ``/api/states`` + ``/api/services`` over REST and the
          registries through the ``send_websocket_message`` bridge, so it
          degrades to a partial overview rather than dying identically on a
          pooled-WS drop; a transport failure must not escape. A token HA
          rejects (``HomeAssistantAuthError``) takes this branch too, but the
          legacy reads use the same token and fail with it.

        Each fallback named here runs when no component answers or with
        ``legacy_component_fallback`` on; by default an outdated or failing component
        is the tool's error (``component_failed``).
        """
        try:
            raw = await self._send_component_overview()
        except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
            if is_unknown_command(exc):
                invalidate_caps(self._client)
                component_failed("ha_mcp_tools/overview", repr(exc), exc)
                return None
            component_failed("ha_mcp_tools/overview", f"refused: {exc!r}", exc)
            legacy = await self._legacy_overview(inputs)
            legacy.setdefault("warnings", []).append(
                f"component overview path failed ({exc}); served via legacy path"
            )
            logger.warning("ha_mcp_tools/overview failed; fell back to legacy: %r", exc)
            return legacy
        except Exception as exc:  # noqa: BLE001
            component_failed("ha_mcp_tools/overview", f"not answered: {exc!r}", exc)
            legacy = await self._legacy_overview(inputs)
            legacy.setdefault("warnings", []).append(
                f"component overview connection error ({exc}); served via legacy path"
            )
            logger.warning(
                "ha_mcp_tools/overview connection error; fell back to legacy: %r", exc
            )
            return legacy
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
        from Core either way, the repairs through ``core_repairs``, each only
        when ``fields=`` asks for its keys.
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
