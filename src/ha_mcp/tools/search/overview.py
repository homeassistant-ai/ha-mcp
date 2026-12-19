"""System overview collection for ``ha_get_overview``.

The input container, the field partitions and the collection methods.
"""

import logging
from dataclasses import dataclass
from typing import Any, cast

from ...client.rest_client import (
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
)
from ...client.websocket_client import get_websocket_client
from ...core_floor import core_floor_warning
from ..component_advice import component_unusable_warning
from ..component_api import (
    ask_component,
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from ..no_component import no_component_only
from ..util_helpers import filter_active_repairs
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
        "ai_insights",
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


# The overview slices the component returns; each must be a list. A missing or
# malformed one means the snapshot can't be trusted, and _overview_via_component
# treats it as a failed component read.
_REQUIRED_OVERVIEW_LIST_SLICES = (
    "states",
    "services",
    "area_registry",
    "entity_registry",
)


def _build_overview_slices(component_result: dict[str, Any]) -> dict[str, Any] | None:
    """The component's slices in the shapes ``get_system_overview`` reads.

    ``states`` and ``services`` stay bare lists; the two registries get the
    ``{success, result}`` envelope ``_extract_registry_list`` and
    ``load_hidden_set`` unwrap. Returns ``None`` when a slice is missing or
    malformed or the component named one in ``slice_errors``.
    """
    result = component_result if isinstance(component_result, dict) else {}
    if result.get("slice_errors"):
        return None
    if not all(isinstance(result.get(k), list) for k in _REQUIRED_OVERVIEW_LIST_SLICES):
        return None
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
        include_notifications: bool,
        include_dismissed_repairs: bool,
    ) -> dict[str, Any]:
        """Collect requested independent sections with full-path error semantics."""
        result: dict[str, Any] = {"success": True}
        if "system_info" in requested_fields:
            await self._fetch_system_info(result, detail_level)
        if requested_fields & _OVERVIEW_NOTIFICATION_FIELDS:
            if include_notifications:
                await self._fetch_notifications(result)
            else:
                result.setdefault("warnings", []).append(
                    "notifications omitted: include_notifications=False"
                )
        if requested_fields & _OVERVIEW_REPAIR_FIELDS:
            await self._fetch_repairs(
                result,
                include_dismissed_repairs,
            )
        return result

    async def _fetch_system_info(
        self, result: dict[str, Any], detail_level: str
    ) -> None:
        """Populate result['system_info'] from Core's ``get_config``, warning on failure.

        Core's fields pass through; ``components`` is the list only at
        ``detail_level="full"`` and ``components_loaded`` counts it at every level.
        """
        try:
            config = await self._client.get_config()
            system_info: dict[str, Any] = {"base_url": self._client.base_url, **config}
            components = system_info.pop("components", None) or []
            system_info["components_loaded"] = len(components)
            if detail_level == "full":
                system_info["components"] = components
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

    async def _fetch_notifications(self, result: dict[str, Any]) -> None:
        """Attach Core's ``persistent_notification/get`` rows, warning on failure."""
        result["notification_count"] = 0
        result["notifications"] = []
        try:
            ws_result = await self._client.send_websocket_message(
                {"type": "persistent_notification/get"}
            )
            if ws_result.get("success"):
                notifications = ws_result.get("result", [])
                result["notification_count"] = len(notifications)
                result["notifications"] = notifications
            else:
                # HA answered and rejected. The pre-seeded zero would otherwise
                # report "none pending" for a section that never ran, the same
                # false negative the transport path already reports.
                err = ws_result.get("error")
                err_msg = (
                    err.get("message") if isinstance(err, dict) else err
                ) or "unknown error"
                result.setdefault("warnings", []).append(
                    f"notifications unavailable: {err_msg}"
                )
        except Exception as e:
            logger.warning(
                "Failed to fetch notifications for overview: %s", e, exc_info=True
            )
            # Leaving the keys off entirely reads as "no notifications", which
            # is a different answer from "could not ask" (#1947).
            result.setdefault("warnings", []).append(f"notifications unavailable: {e}")

    async def _fetch_repairs(
        self, result: dict[str, Any], include_dismissed_repairs_bool: bool
    ) -> None:
        """Attach Core's repairs, recording a failed read in repairs_error.

        With the component they are Core's own ``repairs__get_issues`` answer,
        whole: Core leaves the dismissed ("ignored") ones out unless asked for
        and translates each title and description. Without it, a frozen route,
        they are Core's ``repairs/list_issues`` rows without the texts and a
        warning says so; the dismissed ones are left out unless asked for, as
        on the Repairs page, and ``dismissed_repair_count`` counts them. A
        failed component probe or call is the tool's error instead, as for the
        whole overview, so both stay outside the error handling.
        """
        caps = await get_component_caps(self._client)
        result["repair_count"] = 0
        result["repairs"] = []
        reply = await ask_component(
            self._client,
            "repairs_list",
            args={"include_ignored": include_dismissed_repairs_bool},
        )
        if reply is not None:
            if reply["ok"]:
                result["repairs"] = reply["answer"].get("issues", [])
                result["repair_count"] = len(result["repairs"])
            else:
                error = reply["error"]
                result["repairs_error"] = (
                    "Could not fetch repairs: "
                    f"{error.get('error_text') or error.get('error')}"
                )
            return
        try:
            repairs_result = await self._client.send_websocket_message(
                {"type": "repairs/list_issues"}
            )
            if repairs_result.get("success"):
                all_issues = repairs_result.get("result", {}).get("issues", [])
                visible_issues = filter_active_repairs(
                    all_issues,
                    include_dismissed=include_dismissed_repairs_bool,
                )
                result["repair_count"] = len(visible_issues)
                if dismissed_count := len(all_issues) - len(visible_issues):
                    result["dismissed_repair_count"] = dismissed_count
                result["repairs"] = visible_issues
                if visible_issues:
                    result.setdefault("warnings", []).append(
                        component_unusable_warning(
                            caps, "repairs carry no title or description"
                        )
                    )
            else:
                err = repairs_result.get("error") or {}
                err_msg = (
                    err.get("message") if isinstance(err, dict) else str(err)
                ) or "unknown error"
                logger.warning(
                    "repairs/list_issues returned success=false: %s", err_msg
                )
                result["repairs_error"] = f"Could not fetch repairs: {err_msg}"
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
        - a malformed slice payload (a required slice missing/malformed, or a
          non-empty ``slice_errors`` — ``_build_overview_slices`` returns
          ``None``): treated like the command-error branch (legacy + warning +
          log), so a partial snapshot never serves a silently-degraded overview.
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
        slices = _build_overview_slices(raw.get("result") or {})
        if slices is None:
            component_failed("ha_mcp_tools/overview", "malformed slices")
            legacy = await self._legacy_overview(inputs)
            legacy.setdefault("warnings", []).append(
                "component overview returned malformed slices; served via legacy path"
            )
            logger.warning(
                "ha_mcp_tools/overview returned malformed slices; fell back to legacy"
            )
            return legacy
        return await self._assemble_overview(inputs, slices)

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
        ``/api/config``), notifications (when asked for) and repairs are read
        from Core either way.
        """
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
        await self._fetch_system_info(result, inputs.detail_level)
        if inputs.include_notifications:
            await self._fetch_notifications(result)
        await self._fetch_repairs(result, inputs.include_dismissed_repairs)
        return result
