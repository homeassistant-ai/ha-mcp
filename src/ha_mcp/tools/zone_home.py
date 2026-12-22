"""The home zone's location and radius for ``ha_set_zone``.

Home Assistant keeps them in its general settings, not in the zone storage;
the Zones panel writes them with ``config/core/update``, and Core's zone
integration then moves ``zone.home``. The fields go to that command as given,
and its schema refuses what the settings do not take.
"""

from __future__ import annotations

from typing import Any

from ..client.rest_client import HomeAssistantAPIError, HomeAssistantConnectionError
from .component_advice import component_unusable_warning
from .component_api import get_component_caps
from .helpers import raise_core_refusal
from .ws_waiters import wait_for_state_attributes

HOME_ZONE = "zone.home"
# Core moves zone.home in a listener of its config update, after the reply.
READBACK_TIMEOUT_S = 5.0
_YAML_UNKNOWN = (
    "it is unknown whether general settings in YAML replace this change at the "
    "next start"
)


async def yaml_settings_warning(client: Any) -> list[str]:
    """The warning for a home zone write on a Core with YAML settings.

    Core takes the update, stores it and loads the YAML values again at its next
    start; it does not say which settings YAML holds. Its first update makes it
    report ``storage``, so only the component, which keeps what Core reported at
    its start, can tell. Without it the warning says to install it.
    """
    caps = await get_component_caps(client)
    if caps is None:
        return [component_unusable_warning(caps, _YAML_UNKNOWN)]
    if caps.start_config_source != "yaml":
        return []
    return [
        (
            "Home Assistant reports general settings configured in YAML: a location or "
            "radius set there replaces this one at the next start."
        )
    ]


def is_home_zone_id(zone_id: str) -> bool:
    return zone_id in ("home", HOME_ZONE)


async def set_home_zone(
    client: Any, zone_id: str, given: dict[str, Any], *, wait: bool
) -> dict[str, Any]:
    """Write the given fields with ``config/core/update`` and read
    ``zone.home`` back; Core refuses the whole update for a field it does not
    take."""
    result = await client.send_websocket_message(
        {"type": "config/core/update", **given}
    )
    if not result.get("success"):
        raise_core_refusal(
            "Failed to update the home zone", result, {"zone_id": zone_id}
        )
    response: dict[str, Any] = {
        "success": True,
        "zone_id": "home",
        "entity_id": HOME_ZONE,
        "message": "Successfully updated the home zone",
        "updated_fields": sorted(given),
    }
    # The write is done: a readback that fails is a warning, never an error
    # that invites the same write again.
    try:
        # What Core stored, after its own coercion (a radius becomes an int).
        config = await client.get_config()
        stored = {key: config.get(key) for key in given}
        moved = (
            await wait_for_state_attributes(
                client, HOME_ZONE, stored, timeout=READBACK_TIMEOUT_S
            )
            if wait
            else None
        )
        state = moved or await client.get_entity_state(HOME_ZONE)
    except (HomeAssistantAPIError, HomeAssistantConnectionError) as exc:
        response["warnings"] = [
            f"Home Assistant took the new location, but it was not read back: {exc}"
        ]
        return response
    attributes = response["zone_data"] = state.get("attributes") or {}
    if any(attributes.get(key) != value for key, value in stored.items()):
        response["warnings"] = [
            (
                "Home Assistant took the new location, but zone.home did not show "
                "it yet when read back"
            )
        ]
    return response


async def write_home_zone(
    client: Any, zone_id: str, given: dict[str, Any], *, wait: bool
) -> dict[str, Any]:
    """``set_home_zone``, with ``yaml_settings_warning``."""
    warnings = await yaml_settings_warning(client)
    response = await set_home_zone(client, zone_id, given, wait=wait)
    if warnings:
        response["warnings"] = warnings + response.get("warnings", [])
    return response
