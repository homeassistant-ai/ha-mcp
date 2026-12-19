"""
Configuration management tools for Home Assistant zones.

This module provides tools for listing, creating/updating, and removing
Home Assistant zones (location-based areas for presence automation).
"""

import logging
from typing import Annotated, Any

from pydantic import Field

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp._vendor.fastmcp.tools import tool

from ..backup_helper_target import stored_target
from ..client.exceptions import NO_ANSWER_ERRORS
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantAuthError,
    HomeAssistantCommandError,
    HomeAssistantCommandTimeout,
    HomeAssistantConnectionError,
)
from ..client.websocket_client import get_websocket_client
from ..errors import ErrorCode, create_error_response, create_validation_error
from .auto_backup import with_auto_backup
from .component_api import (
    component_failed,
    component_supports,
    get_component_caps,
    invalidate_caps,
    is_unknown_command,
)
from .config_helpers.create import _execute_create_simple_helper
from .config_helpers.update import _execute_update_simple_helper
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_tool_error,
    register_tool_methods,
    validate_identifier_not_empty,
    ws_failure_code,
)
from .no_component import no_component_only
from .tool_hints import read_only_hints, write_hints
from .ws_waiters import wait_for_entity_removed
from .zone_home import HOME_ZONE, set_home_zone

logger = logging.getLogger(__name__)


def _build_zone_result(
    zones: list[dict[str, Any]], zone_id: str | None, gaps: list[str] | None = None
) -> dict[str, Any]:
    """Assemble the ha_get_zone response from a list of zone records.

    Shared by the legacy ``zone/list`` path and the component ``helpers_list``
    path so the two produce an identical envelope. Without ``zone_id`` returns
    the full list; with one (a zone_id or an entity_id), returns that single
    zone or raises RESOURCE_NOT_FOUND. ``gaps`` names parts of the listing that
    could not be read: they become warnings, and a zone missing from such a
    listing is a read failure, not an absent zone.
    """
    if zone_id is None:
        response: dict[str, Any] = {
            "success": True,
            "count": len(zones),
            "zones": zones,
            "message": f"Found {len(zones)} zone(s)",
        }
        if gaps:
            response["warnings"] = list(gaps)
        return response

    # A stored zone named "Home" has the id "home", like the home zone's row.
    matches = [z for z in zones if zone_id in (z.get("id"), z.get("entity_id"))]
    zone = next((z for z in matches if z.get("editable")), None) or next(
        iter(matches), None
    )
    if zone is None and gaps:
        raise_tool_error(
            create_error_response(
                ErrorCode.SERVICE_CALL_FAILED,
                f"Zone {zone_id} is not among the zones that could be read: "
                + "; ".join(gaps),
                context={"zone_id": zone_id},
                suggestions=["Retry once the entity registry and states can be read"],
            )
        )
    if zone is None:
        available_ids = [z.get("id") for z in zones[:10]]  # Show first 10
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Zone not found: {zone_id}",
                context={
                    "zone_id": zone_id,
                    "available_zone_ids": available_ids,
                },
                suggestions=[
                    "Use ha_get_zone() without zone_id to see all available zones"
                ],
            )
        )
    response = {"success": True, "zone_id": zone_id, "zone": zone}
    if gaps:
        response["warnings"] = list(gaps)
    return response


def _shape_component_zone_record(rec: dict[str, Any]) -> dict[str, Any]:
    """Map one component ``helpers_list`` zone record onto the legacy zone row.

    The component supplies each zone entity's config as ``config``: the stored
    body for a storage zone, and the YAML or core-configuration body for the
    YAML and home zones that ``zone/list`` omits. The row is that body plus
    ``entity_id`` and an ``editable`` / ``source`` (storage, yaml, home)
    discriminator.
    """
    config = rec.get("config")
    out: dict[str, Any] = dict(config) if isinstance(config, dict) else {}
    # The component reads each zone entity's _config, so a zone outside the
    # storage (the home zone, a YAML zone) shows as one without a storage id.
    # Without a _config it falls back to the state attributes and fills the
    # storage id in; Core's editable attribute then marks a YAML zone.
    storage_id = rec.get("storage_id")
    is_yaml = storage_id is None or out.get("editable") is False
    # Storage zones keep their storage id (the key ha_get_zone matches on);
    # YAML zones get their object_id so they can still be fetched by zone_id.
    out["id"] = storage_id if storage_id is not None else rec.get("object_id")
    out["entity_id"] = rec.get("entity_id")
    out["editable"] = not is_yaml
    # A zone.home row becomes "home" once its state is read (_with_home_source).
    out["source"] = "yaml" if is_yaml else "storage"
    return out


def _is_settings_home(state: Any) -> bool:
    """Whether a state is the home zone of the general settings. A YAML zone
    named Home takes the entity_id zone.home in its place; Core's ``editable``
    attribute is false for a YAML zone and true for its own home zone."""
    return (
        isinstance(state, dict)
        and state.get("entity_id") == HOME_ZONE
        and (state.get("attributes") or {}).get("editable") is True
    )


def _with_home_source(
    rows: list[dict[str, Any]], states: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Mark the settings' home zone among the rows outside the storage."""
    if not any(_is_settings_home(state) for state in states):
        return rows
    return [
        {**row, "source": "home"}
        if row.get("entity_id") == HOME_ZONE and row.get("source") == "yaml"
        else row
        for row in rows
    ]


def _with_registry_icons(
    rows: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows with each zone entity's registry icon override as
    ``entity_icon``, beside the stored ``icon`` the Zones editor shows: the
    override is what the map and the zone's state show (#3001)."""
    icons = {e.get("entity_id"): e["icon"] for e in entries if e.get("icon")}
    return [
        {**row, "entity_icon": icons[row["entity_id"]]}
        if row.get("entity_id") in icons
        else row
        for row in rows
    ]


def _with_state(
    rows: list[dict[str, Any]], states: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows with their zone entity's state (how many persons are in it)
    and each state attribute the row does not already hold (who is in it among
    them), as Core serves them for every zone, stored or not."""
    served = {s.get("entity_id"): s for s in states if isinstance(s, dict)}
    shown = []
    for row in rows:
        state = served.get(row.get("entity_id"))
        if state is None:
            shown.append(row)
            continue
        attributes = state.get("attributes")
        shown.append(
            {
                **(attributes if isinstance(attributes, dict) else {}),
                **row,
                "state": state.get("state"),
            }
        )
    return shown


@no_component_only
def _with_occupancy(
    rows: list[dict[str, Any]], states: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The rows with who is in each zone, from the zone entity's state, as the
    route without the component has always given them."""
    occupancy = {
        s.get("entity_id"): {
            key: attrs[key] for key in ("persons", "device_trackers") if key in attrs
        }
        for s in states
        if isinstance(s, dict) and isinstance(attrs := s.get("attributes"), dict)
    }
    return [{**row, **occupancy.get(row.get("entity_id"), {})} for row in rows]


def _shape_component_zone_rows(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Reshape the component's zone ``helpers_list`` result into legacy rows."""
    raw = result.get("helpers")
    records = raw if isinstance(raw, list) else []
    return [
        _shape_component_zone_record(rec)
        for rec in records
        if isinstance(rec, dict) and rec.get("helper_type") == "zone"
    ]


class ZoneTools:
    """Zone configuration management tools for Home Assistant."""

    def __init__(self, client: Any) -> None:
        self._client = client

    @tool(
        name="ha_get_zone",
        tags={"Zones"},
        annotations=read_only_hints("Get Zone", open_world=False),
    )
    @log_tool_usage
    async def ha_get_zone(
        self,
        zone_id: Annotated[
            str | None,
            Field(
                description="Zone ID or entity_id to get details for (from the ha_get_zone() list).",
                default=None,
            ),
        ] = None,
    ) -> dict[str, Any]:
        """Get zone information - list all zones or get details for a specific one.

        Without a zone_id: Lists all Home Assistant zones with their coordinates and radius.
        With a zone_id: Returns detailed configuration for a specific zone.

        EXAMPLES:
        - List all zones: ha_get_zone()
        - Get specific zone: ha_get_zone(zone_id="office")
        - Same zone by entity_id: ha_get_zone(zone_id="zone.office")

        Each zone carries its entity_id and a ``source``: ``storage`` (a zone
        ha_set_zone and ha_remove_zone change, ``editable=true``), ``home``
        (the home zone, from the general settings) or ``yaml``, both
        ``editable=false``. The home zone's latitude, longitude and radius
        can be changed with ha_set_zone; a YAML zone cannot be changed.

        Each zone also carries its zone entity's ``state`` (how many persons
        are in it) and the attributes of that state (``persons`` and
        ``device_trackers`` among them) as Home Assistant serves them; without
        the ha_mcp_tools component, only ``persons`` and ``device_trackers``.

        A stored zone's ``icon`` is the one stored in the zone, which the
        Zones editor shows. ``entity_icon`` is an icon override in the zone
        entity's registry entry: the map and the zone's state show it instead.
        Set or clear the override with ha_set_entity.
        """
        try:
            # Prefer the ha_mcp_tools component's helpers_list, one call for
            # storage and YAML zones. Without it, Core's zone/list (storage
            # only) is joined with the registry and the YAML zones' states;
            # the fallback taxonomy lives in ``_get_zone_via_component``.
            caps = await get_component_caps(self._client)
            if component_supports(caps, "helpers_list"):
                component_response = await self._get_zone_via_component(zone_id)
                if component_response is not None:
                    return component_response

            return await self._legacy_zone_result(zone_id)

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error getting zone(s) (zone_id={zone_id}): {e}")
            exception_to_structured_error(
                e,
                context={"zone_id": zone_id},
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify WebSocket connection is active",
                    "Use ha_get_zone() without zone_id to see all available zones",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises

    async def _get_zone_via_component(
        self, zone_id: str | None
    ) -> dict[str, Any] | None:
        """Serve ha_get_zone from the component's helpers_list; ``None`` ⇒ legacy.

        Error taxonomy mirrors ``_list_helpers_via_component`` in
        tools_config_helpers (§ 4). ``zone`` is always in the collection
        universe, so there is a legacy fallback for every failure:

        - ``unknown_command`` (cached caps went stale after a component
          downgrade): invalidate the caps and return ``None`` so the caller
          serves the legacy listing, silently.
        - any other ``HomeAssistantCommandError`` / ``HomeAssistantCommandTimeout``:
          serve the result from the legacy listing, append a ``warnings[]``
          entry, and ``log.warning``.
        - a response that does not authoritatively enumerate ``zone`` (an older
          component with no ``covered_types``): fall back to legacy silently.
        - ``HomeAssistantConnectionError`` (pooled-WS drop or a failed (re)connect
          in ``get_websocket_client()``): served from the legacy listing (its
          reads ride the ``send_websocket_message`` bridge, so a transport
          failure surfaces there as a structured error or a listing gap rather
          than dying identically), with a ``warnings[]`` entry + ``log.warning``.
          A token HA rejects (``HomeAssistantAuthError``) takes this branch too,
          but the legacy reads use the same token and fail with it.

        Each fallback named here runs when no component answers or with
        ``legacy_component_fallback`` on; by default an outdated or failing component
        is the tool's error (``component_failed``).
        """
        try:
            raw = await self._send_component_zone_list()
        except (HomeAssistantCommandError, HomeAssistantCommandTimeout) as exc:
            if is_unknown_command(exc):
                invalidate_caps(self._client)
                component_failed("ha_mcp_tools/helpers_list", repr(exc), exc)
                return None
            component_failed("ha_mcp_tools/helpers_list", f"refused: {exc!r}", exc)
            response = await self._legacy_zone_result(zone_id)
            response.setdefault("warnings", []).append(
                f"component zone listing failed ({exc}); served via legacy path"
            )
            logger.warning(
                "ha_mcp_tools/helpers_list (zone) failed; fell back to legacy: %r",
                exc,
            )
            return response
        except Exception as exc:  # noqa: BLE001
            component_failed("ha_mcp_tools/helpers_list", f"not answered: {exc!r}", exc)
            response = await self._legacy_zone_result(zone_id)
            response.setdefault("warnings", []).append(
                f"component zone listing connection error ({exc}); "
                "served via legacy path"
            )
            logger.warning(
                "ha_mcp_tools/helpers_list (zone) connection error; "
                "fell back to legacy: %r",
                exc,
            )
            return response
        result = raw.get("result") or {}
        covered = result.get("covered_types")
        if not (isinstance(covered, list) and "zone" in covered):
            # The component did not authoritatively enumerate zones: its
            # failure.
            component_failed("ha_mcp_tools/helpers_list", "no zone coverage")
            return None
        rows = _shape_component_zone_rows(result)
        try:
            entries, registry_error = await self._zone_registry()
        except HomeAssistantConnectionError as exc:
            entries, registry_error = [], str(exc)
        states_error = None
        try:
            states = await self._zone_states(
                [row["entity_id"] for row in rows if row.get("entity_id")]
            )
        except (HomeAssistantAPIError, HomeAssistantConnectionError) as exc:
            states, states_error = [], str(exc)
        # The listing is complete without the registry and the states; only
        # their icons and persons are missing.
        rows = _with_state(_with_registry_icons(rows, entries), states)
        response = _build_zone_result(_with_home_source(rows, states), zone_id)
        if registry_error:
            response.setdefault("warnings", []).append(
                f"Icons set in the entity registry are missing: {registry_error}"
            )
        if states_error:
            response.setdefault("warnings", []).append(
                f"Who is in each zone (persons) is missing: {states_error}"
            )
        return response

    async def _component_ws(self) -> Any:
        """The per-client WebSocket the component commands go over."""
        return await get_websocket_client(
            url=self._client.base_url,
            token=self._client.token,
            verify_ssl=getattr(self._client, "verify_ssl", None),
        )

    async def _send_component_zone_list(self) -> dict[str, Any]:
        """Send one ``ha_mcp_tools/helpers_list`` zone query over the per-client WS."""
        ws = await self._component_ws()
        result: dict[str, Any] = await ws.send_command(
            "ha_mcp_tools/helpers_list",
            helper_types=["zone"],
            include_flow_helpers=False,
        )
        return result

    async def _zone_states(self, entity_ids: list[str]) -> list[dict[str, Any]]:
        """The zones' states through the component's targeted read, or every
        state when the component has no ``states`` command or it fails."""
        caps = await get_component_caps(self._client)
        if component_supports(caps, "states"):
            try:
                ws = await self._component_ws()
                raw = await ws.send_command(
                    "ha_mcp_tools/states", entity_ids=entity_ids
                )
                found = (raw.get("result") or {}).get("states")
                if isinstance(found, dict):
                    return list(found.values())
                logger.warning("ha_mcp_tools/states returned a malformed payload")
                component_failed("ha_mcp_tools/states", "malformed payload")
            # A raw socket reset reaches here unwrapped (send_command keeps
            # writes at-most-once), and every state is still readable.
            except (HomeAssistantCommandError, *NO_ANSWER_ERRORS) as exc:
                if is_unknown_command(exc):
                    invalidate_caps(self._client)
                component_failed("ha_mcp_tools/states", repr(exc), exc)
        states: list[dict[str, Any]] = await self._client.get_states()
        return states

    @no_component_only
    async def _legacy_zone_result(self, zone_id: str | None) -> dict[str, Any]:
        """Serve ha_get_zone from Core's own commands."""
        rows, gaps = await self._legacy_zone_rows()
        return _build_zone_result(rows, zone_id, gaps)

    async def _legacy_zone_rows(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Storage zones from Core's ``zone/list``, then every other zone state.

        A storage row is the stored body with its registry icon; the home
        zone's and YAML zones' rows are their state attributes, with
        ``friendly_name`` as ``name``. Every row carries who is in the zone
        (``persons``, ``device_trackers``) from its state, ``entity_id``,
        ``editable`` and ``source``; the zone entity's ``state`` and its other
        attributes come with the component. The registry links a
        storage zone to its entity (its ``unique_id`` is the zone_id); a zone
        state without such an entry is not stored. Returns the rows and the
        parts that could not be read.
        """
        result = await self._client.send_websocket_message({"type": "zone/list"})
        if not result.get("success"):
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    result.get("error", "Failed to get zones"),
                    context={},
                )
            )
        entries, registry_error = await self._zone_registry()
        entity_ids = {e["unique_id"]: e["entity_id"] for e in entries}
        rows = [
            {
                **item,
                "entity_id": entity_ids.get(item.get("id", "")),
                "editable": True,
                "source": "storage",
            }
            for item in result.get("result") or []
            if isinstance(item, dict)
        ]
        rows = _with_registry_icons(rows, entries)
        if registry_error:
            # Without the registry no zone state can be told apart from a stored zone.
            return rows, [
                (
                    "Zone entity_ids, icons set in the entity registry, and zones "
                    f"outside the zone storage such as 'home', are missing: {registry_error}"
                )
            ]
        try:
            states = await self._client.get_states()
        except (HomeAssistantAPIError, HomeAssistantConnectionError) as exc:
            return rows, [
                (
                    "Zones outside the zone storage such as 'home', and who is in "
                    f"each zone, are missing: {exc}"
                )
            ]
        rows = _with_occupancy(rows, states)
        stored = set(entity_ids.values())
        for state in states:
            entity_id = state.get("entity_id", "") if isinstance(state, dict) else ""
            if not entity_id.startswith("zone.") or entity_id in stored:
                continue
            attrs = dict(state.get("attributes") or {})
            object_id = entity_id.split(".", 1)[1]
            name = attrs.pop("friendly_name", object_id)
            rows.append(
                {
                    **attrs,
                    "name": name,
                    "id": object_id,
                    "entity_id": entity_id,
                    "editable": False,
                    "source": "home" if _is_settings_home(state) else "yaml",
                }
            )
        return rows, []

    async def _zone_registry(self) -> tuple[list[dict[str, Any]], str | None]:
        """The zone integration's registry entries, or the reason they are missing."""
        listed = await self._client.send_websocket_message(
            {"type": "config/entity_registry/list"}
        )
        if not listed.get("success"):
            return [], (
                "the entity registry could not be read: "
                f"{listed.get('error', 'Unknown error')}"
            )
        return [
            e
            for e in listed.get("result") or []
            if isinstance(e, dict)
            and e.get("platform") == "zone"
            and e.get("unique_id")
        ], None

    async def _zone_state(self, entity_id: str) -> dict[str, Any] | None:
        try:
            state = await self._client.get_entity_state(entity_id)
        except HomeAssistantAPIError as exc:
            if exc.status_code == 404:
                return None
            raise
        if not isinstance(state, dict) or not state:
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    f"Could not read the state of {entity_id}",
                    context={"entity_id": entity_id},
                )
            )
        return state

    async def _resolve_zone(
        self, zone_id: str, *, allow_home: bool = False
    ) -> tuple[str | None, str | None]:
        """The entity_id and storage zone_id of a stored zone, given its
        entity_id or zone_id; with ``allow_home``, ``(zone.home, None)`` for
        the home zone, which is not stored.

        Resolved as ``stored_target`` resolves it, and so as the zone backups
        do: a bare ``zone_id`` is a storage id from ``zone/list``, and
        ``zone.<name>`` is the zone whose registry entry has that entity_id. A
        renamed entity can carry another zone's id as its name, so a bare id
        never names an entity, and a repeated removal deletes nothing.
        The entity_id is None for a stored zone without a registry entry. The
        home zone and YAML zones are not in the storage; Core gives them no
        ``unique_id``, so they have no registry entry.
        """
        listed = await self._client.send_websocket_message({"type": "zone/list"})
        if not listed.get("success"):
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    f"Could not find zone {zone_id}: "
                    f"{listed.get('error', 'Failed to get zones')}",
                    context={"zone_id": zone_id},
                )
            )
        entries, registry_error = await self._zone_registry()
        if registry_error:
            raise_tool_error(
                create_error_response(
                    ErrorCode.SERVICE_CALL_FAILED,
                    f"Could not find zone {zone_id}: {registry_error}",
                    context={"zone_id": zone_id},
                )
            )
        stored = {str(zone.get("id")) for zone in listed.get("result") or []}
        storage_id, entity = stored_target("zone", zone_id, stored, entries)
        if storage_id in stored:
            return entity, storage_id
        entity_id = zone_id if zone_id.startswith("zone.") else f"zone.{zone_id}"
        # A registry entry links a stored zone, so only a state without one is
        # a YAML or the home zone.
        linked = any(entry.get("entity_id") == entity_id for entry in entries)
        state = None if linked else await self._zone_state(entity_id)
        if allow_home and _is_settings_home(state):
            return entity_id, None
        if _is_settings_home(state):
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"Zone {entity_id} is the home zone, not a stored zone, so "
                    "ha_remove_zone cannot remove it; ha_set_zone("
                    f"zone_id='{entity_id}') writes it with config/core/update.",
                    context={"zone_id": zone_id, "entity_id": entity_id},
                )
            )
        if state is not None:
            raise_tool_error(
                create_error_response(
                    ErrorCode.RESOURCE_NOT_FOUND,
                    f"Zone {entity_id} is not a stored zone: it is defined in "
                    "YAML, so the zone tools cannot change or remove it.",
                    context={"zone_id": zone_id, "entity_id": entity_id},
                    suggestions=["Edit a YAML zone in configuration.yaml"],
                )
            )
        raise_tool_error(
            create_error_response(
                ErrorCode.RESOURCE_NOT_FOUND,
                f"Zone not found: {zone_id}",
                context={"zone_id": zone_id},
                suggestions=[
                    "Use ha_get_zone() without zone_id to see all available zones",
                    (
                        "A zone_id without 'zone.' is a storage id; name a zone "
                        "by its entity with the full entity_id"
                    ),
                ],
            )
        )
        # CodeQL (py/mixed-returns) reads raise_tool_error as returning.
        raise AssertionError("unreachable: raise_tool_error always raises")

    @tool(
        name="ha_set_zone",
        tags={"Zones"},
        annotations=write_hints(
            "Set Zone", destructive=True, idempotent=False, open_world=False
        ),
    )
    @with_auto_backup(domain="zone", id_param="zone_id")
    @log_tool_usage
    async def ha_set_zone(
        self,
        name: Annotated[
            str | None,
            Field(
                description="Display name for the zone",
                default=None,
            ),
        ] = None,
        latitude: Annotated[
            float | None,
            Field(
                description="Latitude coordinate of the zone center",
                default=None,
            ),
        ] = None,
        longitude: Annotated[
            float | None,
            Field(
                description="Longitude coordinate of the zone center",
                default=None,
            ),
        ] = None,
        zone_id: Annotated[
            str | None,
            Field(
                description="Zone ID or entity_id of the zone to update (from ha_get_zone)",
                default=None,
            ),
        ] = None,
        radius: Annotated[
            float | None,
            Field(
                description="Radius of the zone in meters; Home Assistant uses 100 when it is omitted on create",
                default=None,
            ),
        ] = None,
        icon: Annotated[
            str | None,
            Field(
                description="Material Design Icon (e.g., 'mdi:briefcase'), stored in the zone as the Home Assistant zone dialog stores it. Home Assistant keeps a zone's stored icon on update: it can be changed but not removed, so '' leaves it. An icon override in the entity registry (ha_get_zone's entity_icon) is set or cleared with ha_set_entity",
                default=None,
            ),
        ] = None,
        passive: Annotated[
            bool | None,
            Field(
                description="Passive mode: the zone is hidden in the frontend and not used for device tracker state, but automations can still use it (false when omitted on create)",
                default=None,
            ),
        ] = None,
        wait: Annotated[
            bool,
            Field(
                description="Wait for the zone to be queryable before returning. Set to False for bulk operations.",
                default=True,
            ),
        ] = True,
    ) -> dict[str, Any]:
        """Create or update a Home Assistant zone.

        Omit zone_id to create a new zone (name, latitude, longitude required).
        Provide zone_id to update an existing zone (only specified fields change).
        The home zone (zone_id 'zone.home', or 'home' when no stored zone has
        that id) is written to Home Assistant's general settings with
        config/core/update, whose schema refuses a field they do not take.
        YAML zones cannot be changed.

        EXAMPLES:
        - Create: ha_set_zone(name="Office", latitude=40.7128, longitude=-74.0060, radius=150, icon="mdi:briefcase")
        - Update: ha_set_zone(zone_id="office", radius=200)
        - Update by entity_id: ha_set_zone(zone_id="zone.office", radius=200)
        - Move the home zone: ha_set_zone(zone_id="zone.home", radius=250)
        """
        operation = "create"
        try:
            # ``None`` stays the documented "create-new" sentinel; explicit
            # empty/whitespace ``zone_id`` would silently route to the
            # create branch below and surface "name, latitude, longitude
            # required" instead of the actual cause (unusable ``zone_id``).
            if zone_id is not None:
                validate_identifier_not_empty(
                    zone_id,
                    "zone_id",
                    suggestions=[
                        "Omit zone_id entirely to create a new zone",
                        "Pass a valid zone_id to update an existing zone",
                    ],
                    context={"action": "set"},
                )
            fields = {
                key: value
                for key, value in (
                    ("latitude", latitude),
                    ("longitude", longitude),
                    ("radius", radius),
                    ("passive", passive),
                )
                if value is not None
            }
            if zone_id:
                operation = "update"
                updated = [
                    key
                    for key, value in (
                        ("name", name),
                        ("latitude", latitude),
                        ("longitude", longitude),
                        ("radius", radius),
                        ("icon", icon),
                        ("passive", passive),
                    )
                    if value is not None
                ]
                if not updated:
                    raise_tool_error(
                        create_validation_error(
                            "No fields to update. Provide at least one field to change.",
                            context={"zone_id": zone_id},
                        )
                    )
                entity_id, storage_id = await self._resolve_zone(
                    zone_id, allow_home=True
                )
                if storage_id is None:
                    given = {
                        "name": name,
                        "icon": icon,
                        "passive": passive,
                        **fields,
                    }
                    return await set_home_zone(
                        self._client,
                        zone_id,
                        {k: v for k, v in given.items() if v is not None},
                        wait=wait,
                    )
                # The helper write path takes the storage id first.
                result = await _execute_update_simple_helper(
                    self._client,
                    "zone",
                    entity_id or storage_id,
                    storage_id,
                    name,
                    icon,
                    None,
                    None,
                    None,
                    wait,
                    False,
                    fields,
                )
                response = _zone_write_response(result, storage_id, "updated")
                response["updated_fields"] = updated
                return response

            # Core's zone/create names a missing field itself, the name included.
            result = await _execute_create_simple_helper(
                self._client,
                "zone",
                name,
                icon,
                None,
                None,
                None,
                wait,
                False,
                fields,
            )
            return _zone_write_response(result, None, "created")

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(
                f"Error in ha_set_zone ({operation}, zone_id={zone_id}, name={name}): {e}"
            )
            exception_to_structured_error(
                e,
                context={"zone_id": zone_id, "operation": operation},
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify coordinates are valid"
                    if operation == "create"
                    else "Verify zone_id exists using ha_get_zone()",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises

    @tool(
        name="ha_remove_zone",
        tags={"Zones"},
        annotations=write_hints(
            "Remove Zone", destructive=True, idempotent=True, open_world=False
        ),
    )
    @with_auto_backup(domain="zone", id_param="zone_id")
    @log_tool_usage
    async def ha_remove_zone(
        self,
        zone_id: Annotated[
            str,
            Field(description="Zone ID or entity_id of the zone to remove"),
        ],
        wait: Annotated[
            bool,
            Field(
                description="Wait for the zone to be gone before returning. Set to False for bulk operations.",
                default=True,
            ),
        ] = True,
    ) -> dict[str, Any]:
        """
        Remove a Home Assistant zone.

        EXAMPLES:
        - Remove zone: ha_remove_zone("office")
        - Remove by entity_id: ha_remove_zone("zone.office")

        **WARNING:** Removing a zone used in automations may cause those automations to fail.
        Use ha_get_zone() to find the zone_id for the zone you want to remove.

        **NOTE:** Zones defined in YAML, and the home zone, cannot be removed here.
        """
        try:
            # Empty/whitespace would surface as a misleading HA delete-failure.
            validate_identifier_not_empty(
                zone_id,
                "zone_id",
                suggestions=["Use ha_get_zone() to find existing zone_ids"],
                context={"operation": "remove_zone"},
            )
            entity_id, storage_id = await self._resolve_zone(zone_id)
            result = await self._client.send_websocket_message(
                {"type": "zone/delete", "zone_id": storage_id}
            )
            if not result.get("success"):
                raise_tool_error(
                    create_error_response(
                        ws_failure_code(result),
                        f"Failed to remove zone {entity_id or storage_id}: "
                        f"{result.get('error', 'Unknown error')}",
                        context={"zone_id": zone_id, "entity_id": entity_id},
                        suggestions=[
                            "Use ha_get_zone() without zone_id to see all available zones",
                        ],
                    )
                )
            response: dict[str, Any] = {
                "success": True,
                "zone_id": storage_id,
                "entity_id": entity_id,
                "message": f"Successfully removed zone: {entity_id or storage_id}",
            }
            if entity_id is None:
                not_waited = ", so the removal was not waited on" if wait else ""
                response["warnings"] = [
                    f"Zone {storage_id} had no entity in the registry{not_waited}."
                ]
                return response
            if not wait:
                return response
            try:
                if not await wait_for_entity_removed(self._client, entity_id):
                    response["warnings"] = [
                        (
                            f"Deletion confirmed but {entity_id} is still present "
                            "after the wait window."
                        )
                    ]
            except (HomeAssistantConnectionError, HomeAssistantAuthError) as e:
                response["warnings"] = [
                    f"Deletion confirmed but removal verification failed: {e}"
                ]
            return response

        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error(f"Error removing zone (zone_id={zone_id}): {e}")
            exception_to_structured_error(
                e,
                context={"zone_id": zone_id},
                suggestions=[
                    "Check Home Assistant connection",
                    "Verify zone_id exists using ha_get_zone()",
                ],
            )
            return None  # unreachable: exception_to_structured_error always raises


def _zone_write_response(
    result: dict[str, Any], storage_id: str | None, verb: str
) -> dict[str, Any]:
    """Reshape the helper write path's response into ha_set_zone's."""
    data = result.get("data") or {}
    response: dict[str, Any] = {
        "success": True,
        "zone_data": data,
        "zone_id": data.get("id", storage_id),
        "entity_id": result.get("entity_id"),
        "message": f"Successfully {verb} zone: {data.get('name', storage_id)}",
    }
    if result.get("warnings"):
        response["warnings"] = result["warnings"]
    return response


def register_zone_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant zone configuration tools."""
    register_tool_methods(mcp, ZoneTools(client))
