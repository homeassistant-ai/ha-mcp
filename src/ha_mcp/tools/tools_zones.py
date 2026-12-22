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
from ..client.rest_client import (
    HomeAssistantAPIError,
    HomeAssistantCommandNotSent,
    HomeAssistantConnectionError,
)
from ..errors import ErrorCode, create_error_response, create_validation_error
from .auto_backup import with_auto_backup
from .config_helpers.create import _created_entity_id
from .config_helpers.icon_route import note_hidden_icon
from .helpers import (
    exception_to_structured_error,
    log_tool_usage,
    raise_core_refusal,
    raise_tool_error,
    register_tool_methods,
    validate_identifier_not_empty,
)
from .tool_hints import read_only_hints, write_hints
from .ws_waiters import verify_entity_removed
from .zone_home import HOME_ZONE, write_home_zone

logger = logging.getLogger(__name__)


def _build_zone_result(
    zones: list[dict[str, Any]], zone_id: str | None, gaps: list[str] | None = None
) -> dict[str, Any]:
    """Assemble the ha_get_zone response from a list of zone records.

    Without ``zone_id`` returns the full list; with one (a zone_id or an
    entity_id), returns that single zone or raises RESOURCE_NOT_FOUND. ``gaps``
    names parts of the listing that could not be read: they become warnings,
    and a zone missing from such a listing is a read failure, not an absent
    zone.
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


def _is_settings_home(state: Any) -> bool:
    """Whether a state is the home zone of the general settings. A YAML zone
    named Home takes the entity_id zone.home in its place; Core's ``editable``
    attribute is false for a YAML zone and true for its own home zone."""
    return (
        isinstance(state, dict)
        and state.get("entity_id") == HOME_ZONE
        and (state.get("attributes") or {}).get("editable") is True
    )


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
    them), as Core serves them for every zone, stored or not. A stored zone
    takes no ``icon`` from there: a registry override would read as stored."""
    served = {s.get("entity_id"): s for s in states if isinstance(s, dict)}
    shown = []
    for row in rows:
        state = served.get(row.get("entity_id"))
        if state is None:
            shown.append(row)
            continue
        attributes = dict(state.get("attributes") or {})
        if row["source"] == "storage":
            attributes.pop("icon", None)
        shown.append({**attributes, **row, "state": state.get("state")})
    return shown


def _rows_outside_storage(
    states: list[dict[str, Any]], stored_entities: set[str]
) -> list[dict[str, Any]]:
    """A row for each zone state no stored zone has: the home zone and the YAML
    zones, which ``zone/list`` leaves out."""
    rows = []
    for state in states:
        entity_id = state.get("entity_id", "") if isinstance(state, dict) else ""
        if not entity_id.startswith("zone.") or entity_id in stored_entities:
            continue
        object_id = entity_id.split(".", 1)[1]
        rows.append(
            {
                "name": (state.get("attributes") or {}).get("friendly_name", object_id),
                "id": object_id,
                "entity_id": entity_id,
                "editable": False,
                "source": "home" if _is_settings_home(state) else "yaml",
            }
        )
    return rows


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

        WHEN NOT TO USE:
        - Which zone a person or tracker is in: ha_get_state.
        - Finding entities by name, area or label: ha_search.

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
        ``device_trackers`` among them) as Home Assistant serves them.

        A stored zone's ``icon`` is the one stored in the zone, which the
        Zones editor shows. ``entity_icon`` is an icon override in the zone
        entity's registry entry: the map and the zone's state show it instead.
        Set or clear the override with ha_set_entity.
        """
        try:
            rows, gaps = await self._zone_rows()
            return _build_zone_result(rows, zone_id, gaps)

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

    async def _zone_rows(self) -> tuple[list[dict[str, Any]], list[str]]:
        """Every zone, and the parts of the listing that could not be read.

        Core's ``zone/list`` serves the stored zones, and the registry links
        each to its entity (its ``unique_id`` is the zone_id); a zone state
        without such an entry is the home zone's or a YAML zone's.
        """
        listed = await self._client.send_websocket_message({"type": "zone/list"})
        if not listed.get("success"):
            raise_core_refusal("Failed to list zones", listed)
        entries, registry_error = await self._zone_registry()
        entity_ids = {e["unique_id"]: e["entity_id"] for e in entries}
        rows = [
            {
                **item,
                "entity_id": entity_ids.get(item.get("id", "")),
                "editable": True,
                "source": "storage",
            }
            for item in listed.get("result") or []
        ]
        if registry_error:
            # Without the registry no zone state can be told apart from a stored zone.
            return rows, [
                (
                    "Zone entity_ids and states, icons set in the entity registry, "
                    "and zones outside the zone storage such as 'home', are "
                    f"missing: {registry_error}"
                )
            ]
        rows = _with_registry_icons(rows, entries)
        try:
            states = await self._client.get_states()
        except (HomeAssistantAPIError, HomeAssistantConnectionError) as exc:
            return rows, [
                (
                    "Zones outside the zone storage such as 'home', and each zone's "
                    f"state, are missing: {exc}"
                )
            ]
        rows += _rows_outside_storage(states, set(entity_ids.values()))
        return _with_state(rows, states), []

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
            raise_core_refusal(
                f"Could not find zone {zone_id}", listed, {"zone_id": zone_id}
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

    async def _write_zone(self, command: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Send ``command`` with ``fields``; the zone as Core stored it."""
        context = {"zone_id": fields.get("zone_id"), "name": fields.get("name")}
        try:
            result = await self._client.send_websocket_message(
                {**fields, "type": command}
            )
        except HomeAssistantCommandNotSent:
            raise
        except HomeAssistantConnectionError as exc:
            exception_to_structured_error(
                exc,
                context={**context, "write_outcome_unknown": True},
                suggestions=[
                    (
                        "Home Assistant may have taken the change: check with "
                        "ha_get_zone() before retrying"
                    )
                ],
            )
        if not result.get("success"):
            raise_core_refusal(f"{command} failed", result, context)
        zone: dict[str, Any] = result["result"]
        return zone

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
                description="Material Design Icon (e.g., 'mdi:briefcase'), stored in the zone as the Home Assistant zone dialog stores it. Home Assistant refuses an empty icon, so a stored icon can be changed but not removed. An icon override in the entity registry (ha_get_zone's entity_icon) is set or cleared with ha_set_entity",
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
                description="For the home zone: wait until its state shows the new values. Home Assistant answers for any other zone once its state is up to date.",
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
        A YAML zone cannot be changed.

        WHEN NOT TO USE:
        - A zone entity's area, labels, entity_id or icon override: ha_set_entity.
        - Removing a zone: ha_remove_zone.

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
            given = {
                "name": name,
                "latitude": latitude,
                "longitude": longitude,
                "radius": radius,
                "icon": icon,
                "passive": passive,
            }
            fields = {k: v for k, v in given.items() if v is not None}
            if not zone_id:
                # Core's zone/create names a missing field itself.
                zone = await self._write_zone("zone/create", fields)
                entity_id, registry_error = await _created_entity_id(
                    self._client, "zone", zone
                )
                response = _zone_write_response(
                    zone, entity_id, "created", registry_error
                )
            else:
                operation = "update"
                if not fields:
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
                    return await write_home_zone(
                        self._client, zone_id, fields, wait=wait
                    )
                zone = await self._write_zone(
                    "zone/update", {"zone_id": storage_id, **fields}
                )
                response = _zone_write_response(zone, entity_id, "updated")
                response["updated_fields"] = list(fields)
            warnings = response.pop("warnings", [])
            await note_hidden_icon(self._client, entity_id, icon, warnings)
            if warnings:
                response["warnings"] = warnings
            return response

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

        WHEN NOT TO USE:
        - Changing or renaming a zone: ha_set_zone.
        - Removing only a zone's registry entry: ha_remove_entity.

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
                raise_core_refusal(
                    f"Failed to remove zone {entity_id or storage_id}",
                    result,
                    {"zone_id": zone_id, "entity_id": entity_id},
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
            await verify_entity_removed(self._client, entity_id, response)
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
    data: dict[str, Any],
    entity_id: str | None,
    verb: str,
    registry_error: str | None = None,
) -> dict[str, Any]:
    """ha_set_zone's response for the zone as Core stored it."""
    storage_id = data["id"]
    response: dict[str, Any] = {
        "success": True,
        "zone_data": data,
        "zone_id": storage_id,
        "entity_id": entity_id,
        "message": f"Successfully {verb} zone: {data.get('name', storage_id)}",
    }
    if entity_id is None:
        reason = f": {registry_error}" if registry_error else ""
        response["warnings"] = [f"No entity was found for zone {storage_id}{reason}"]
    return response


def register_zone_tools(mcp: Any, client: Any, **kwargs: Any) -> None:
    """Register Home Assistant zone configuration tools."""
    register_tool_methods(mcp, ZoneTools(client))
