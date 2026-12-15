"""Builders for the config/entity_registry/update message of ha_set_entity."""

from collections.abc import Awaitable, Callable
from typing import Any, NoReturn

from ..errors import ErrorCode, create_entity_not_found_error, create_error_response
from .component_api import ask_component
from .entity_registry_reads import NotInRegistry
from .helpers import (
    clearable_value,
    get_entity_state_or_none,
    raise_core_refusal,
    raise_tool_error,
)
from .no_component import no_component_only


async def automatic_entity_id(
    client: Any, entity_id: str, name: str | None, area_id: str | None
) -> str:
    """The entity_id Core would generate for the entry (the UI's restore),
    with the call's unsaved ``name`` and ``area_id`` as Core's
    ``overrides``."""
    request: dict[str, Any] = {
        "type": "config/entity_registry/get_automatic_entity_ids",
        "entity_ids": [entity_id],
    }
    overrides = {
        key: clearable_value(value, key)
        for key, value in (("name", name), ("area_id", area_id))
        if value is not None
    }
    result = await client.send_websocket_message(
        {**request, "overrides": {entity_id: overrides}} if overrides else request,
    )
    what = f"No automatic entity_id for {entity_id}"
    context = {"entity_id": entity_id}
    if not result.get("success"):
        raise_core_refusal(what, result, context)
    # Core lowercases the ids it is sent and keys its reply so.
    automatic = (result.get("result") or {}).get(entity_id.lower())
    if not automatic:
        raise_tool_error(
            create_error_response(
                ErrorCode.ENTITY_NOT_FOUND,
                f"{what}: not in the entity registry",
                context=context,
                suggestions=["Use ha_search() to find valid entity IDs"],
            )
        )
    return str(automatic)


SENSOR_UNITS = "sensor/device_class_convertible_units"
NUMBER_UNITS = "number/device_class_convertible_units"
WEATHER_UNITS = "weather/convertible_units"


async def reject_unusable_options(
    client: Any,
    entity_id: str,
    options: dict[str, dict[str, Any]] | None,
    fetch_entity: Callable[[str], Awaitable[dict[str, Any]]],
) -> list[str]:
    """Refuse a unit (and, for a sensor, a display precision) the entity cannot use.

    ``config/entity_registry/update`` stores any option unchecked, and the
    entity then ignores it. A sensor's options are judged by the check of Core's
    own settings tool, which the component runs; a number's and a weather
    entity's units by the lists Core gives the entity settings dialog. Returns a
    warning for each list Core refuses to give, whose option goes unchecked.
    """
    options = options or {}
    warnings: list[str | None] = []
    if sensor := options.get("sensor"):
        verdict = await ask_component(
            client, "sensor_option_check", entity_id=entity_id, options=sensor
        )
        if verdict is None:
            warnings.append(
                await _check_sensor_unit_without_component(
                    client, entity_id, sensor, fetch_entity
                )
            )
        elif verdict["refusal"]:
            raise_tool_error(
                create_error_response(
                    ErrorCode.VALIDATION_INVALID_PARAMETER,
                    verdict["refusal"],
                    context={"entity_id": entity_id, "options": {"sensor": sensor}},
                )
            )
    if number := options.get("number"):
        warnings.append(
            await _check_number_unit(client, entity_id, number, fetch_entity)
        )
    if weather := options.get("weather"):
        warnings.append(await _check_weather_units(client, entity_id, weather))
    return [warning for warning in warnings if warning]


@no_component_only
async def _check_sensor_unit_without_component(
    client: Any,
    entity_id: str,
    options: dict[str, Any],
    fetch_entity: Callable[[str], Awaitable[dict[str, Any]]],
) -> str | None:
    """The sensor's unit against the list Core gives the entity settings dialog.

    The device class is the integration's (``original_device_class``): the
    sensor converts with its own device class, not one set in the registry.
    """
    unit = options.get("unit_of_measurement")
    if unit is None or not entity_id.lower().startswith("sensor."):
        return None
    try:
        entry = await fetch_entity(entity_id)
    except NotInRegistry:
        return None  # Core refuses options for an entity it does not register
    device_class = entry.get("original_device_class")
    units, unchecked = await _device_class_units(client, SENSOR_UNITS, device_class)
    if unchecked is None and unit not in units:
        _refuse_unit(entity_id, "unit_of_measurement", unit, units, device_class)
    return unchecked


async def _check_number_unit(
    client: Any,
    entity_id: str,
    options: dict[str, Any],
    fetch_entity: Callable[[str], Awaitable[dict[str, Any]]],
) -> str | None:
    """Core converts a number only between the units it lists, so one that shows
    another unit today has none to choose from."""
    unit = options.get("unit_of_measurement")
    if unit is None:
        return None
    try:
        entry = await fetch_entity(entity_id)
    except NotInRegistry:
        return None  # Core refuses options for an entity it does not register
    device_class = None
    if entry["entity_id"].startswith("number."):
        device_class = entry["original_device_class"]
    units, unchecked = await _device_class_units(client, NUMBER_UNITS, device_class)
    if unchecked is not None:
        return unchecked
    state = await get_entity_state_or_none(client, entity_id) if units else None
    if state and state["attributes"].get("unit_of_measurement") not in units:
        units = []
    if unit not in units:
        _refuse_unit(entity_id, "unit_of_measurement", unit, units, device_class)
    return None


async def _check_weather_units(
    client: Any, entity_id: str, options: dict[str, Any]
) -> str | None:
    """Each unit against Core's list for its option."""
    given = {key: unit for key, unit in options.items() if unit is not None}
    if not given:
        return None
    listed, unchecked = await _listed_units(client, {"type": WEATHER_UNITS})
    if unchecked is not None:
        return unchecked
    is_weather = entity_id.lower().startswith("weather.")
    for key, unit in given.items():
        if key in listed and not (is_weather and unit in listed[key]):
            _refuse_unit(entity_id, key, unit, listed[key] if is_weather else [])
    return None


async def _device_class_units(
    client: Any, command: str, device_class: str | None
) -> tuple[Any, str | None]:
    if not device_class:
        return [], None
    return await _listed_units(client, {"type": command, "device_class": device_class})


async def _listed_units(client: Any, request: dict[str, Any]) -> tuple[Any, str | None]:
    """The units Core lists for ``request``, or the warning that it refused to."""
    reply = await client.send_websocket_message(request)
    if reply.get("success"):
        return reply["result"]["units"], None
    return None, (
        "The unit was not checked against the units Home Assistant lists: "
        f"{request['type']} answered {reply.get('error')!r}"
    )


def _refuse_unit(
    entity_id: str,
    option: str,
    unit: Any,
    units: list[str | None],
    device_class: str | None = None,
) -> NoReturn:
    # Core lists null for a device class that also takes no unit.
    named = [unit for unit in units if unit]
    context = {"entity_id": entity_id, option: unit, "convertible_units": units}
    if device_class:
        context["device_class"] = device_class
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{unit!r} is not among the units Home Assistant lists for "
            f"{entity_id}'s {option}",
            context=context,
            suggestions=[
                f"Use one of: {', '.join(named)}"
                if named
                else "Home Assistant lists no units this entity converts to"
            ],
        )
    )


def reject_name_with_use_device_name(
    name: str | None, use_device_name: bool | None
) -> None:
    """Both write the same registry field with different meanings."""
    if name is not None and use_device_name is not None:
        raise_tool_error(
            create_error_response(
                ErrorCode.VALIDATION_INVALID_PARAMETER,
                "name and use_device_name cannot be combined: use_device_name "
                "replaces the name override with the device name",
                suggestions=[
                    "Pass use_device_name=True alone to follow the device name",
                    "Pass name alone to set a custom name ('' reverts to the default)",
                ],
            )
        )


def reject_use_device_name_without_device(
    entity_id: str, entry: dict[str, Any]
) -> None:
    """A device-less entity has no device name; Core would render an empty name."""
    if entry.get("device_id"):
        return
    raise_tool_error(
        create_error_response(
            ErrorCode.VALIDATION_INVALID_PARAMETER,
            f"{entity_id} has no device, so there is no device name to follow",
            context={"entity_id": entity_id},
            suggestions=["Pass name='<text>' to give the entity a custom name"],
        )
    )


async def ensure_use_device_name_allowed(
    use_device_name: bool | None,
    entity_id: str,
    fetch_entity: Callable[[str], Awaitable[dict[str, Any]]],
) -> dict[str, Any] | None:
    """use_device_name=True needs an entity with a device.

    Returns the entry it read for use_device_name=True (the main-entity
    write is built from it), else None.
    """
    if not use_device_name:
        return None
    try:
        current = await fetch_entity(entity_id)
    except NotInRegistry:
        raise_tool_error(
            create_entity_not_found_error(
                entity_id, details=f"{entity_id} has no entity registry entry."
            )
        )
    reject_use_device_name_without_device(entity_id, current)
    return current


def is_main_entity(entry: dict[str, Any]) -> bool:
    """An entity with no name of its own is the main entity of its device."""
    own_name = entry.get("name")
    if own_name is None:
        own_name = entry.get("original_name")
    return not own_name


def main_entity_fields(entry: dict[str, Any]) -> dict[str, Any]:
    """What the entity dialog's "Main entity of the device" switch writes.

    The main entity gets its unchanged name back, as the dialog sends it, so
    Core changes nothing and returns the entry. Otherwise "" overrides an
    integration name (None is enough without one) and the entity leaves its
    own area for the device's.
    """
    if is_main_entity(entry):
        return {"name": entry.get("name")}
    fields: dict[str, Any] = {"name": "" if entry.get("original_name") else None}
    if entry.get("area_id") is not None:
        fields["area_id"] = None
    return fields


def build_name_visibility_fields(
    message: dict[str, Any],
    updates_made: list[str],
    area_id: str | None,
    name: str | None,
    icon: str | None,
    device_class: str | None,
    use_device_name: bool | None = None,
    entry: dict[str, Any] | None = None,
) -> None:
    """Add basic positioning/appearance fields to the update message.

    ``entry`` is the current registry entry, read for use_device_name=True.
    """
    if area_id is not None:
        area_id = clearable_value(area_id, "area_id")
        message["area_id"] = area_id
        updates_made.append(f"area_id='{area_id}'" if area_id else "area cleared")
    if name is not None:
        name = clearable_value(name, "name")
        message["name"] = name
        updates_made.append(f"name='{name}'" if name else "name cleared")
    if use_device_name is False:
        message["name"] = None
        updates_made.append("name cleared")
    elif use_device_name:
        assert entry is not None  # read by ensure_use_device_name_allowed
        already_main = is_main_entity(entry)
        fields = main_entity_fields(entry)
        # An explicit area_id goes to Core, which refuses it on a main entity
        if area_id is not None:
            fields.pop("area_id", None)
        message.update(fields)
        updates_made.append(
            "already the main entity" if already_main else "main entity of the device"
        )
        if "area_id" in fields:
            updates_made.append("area cleared: follows the device's area")
    if icon is not None:
        icon = clearable_value(icon, "icon")
        message["icon"] = icon
        updates_made.append(f"icon='{icon}'" if icon else "icon cleared")
    if device_class is not None:
        device_class = clearable_value(device_class, "device_class")
        message["device_class"] = device_class
        updates_made.append(
            f"device_class='{device_class}'" if device_class else "device_class cleared"
        )


def build_state_tag_fields(
    message: dict[str, Any],
    updates_made: list[str],
    enabled: bool | None,
    hidden: bool | None,
    parsed_aliases: list[str | None] | None,
    parsed_categories: dict[str, str | None] | None,
    final_labels: list[str] | None,
    label_operation: str,
    parsed_labels: list[str] | None,
) -> None:
    """Add enabled/hidden/alias/category/label fields to the update message."""
    if enabled is not None:
        message["disabled_by"] = None if enabled else "user"
        updates_made.append("enabled" if enabled else "disabled")
    if hidden is not None:
        message["hidden_by"] = "user" if hidden else None
        updates_made.append("hidden" if hidden else "visible")
    if parsed_aliases is not None:
        message["aliases"] = parsed_aliases
        updates_made.append(f"aliases={parsed_aliases}")
    if parsed_categories is not None:
        message["categories"] = parsed_categories
        updates_made.append(f"categories={parsed_categories}")
    if final_labels is not None:
        message["labels"] = final_labels
        if label_operation == "set":
            updates_made.append(f"labels={final_labels}")
        elif label_operation == "add":
            updates_made.append(f"labels added: {parsed_labels} -> {final_labels}")
        else:  # remove
            updates_made.append(f"labels removed: {parsed_labels} -> {final_labels}")
