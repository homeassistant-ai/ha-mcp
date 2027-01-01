"""An entity's settings in Core, read, checked and written in process.

``ha_mcp_tools/exposure_settings`` returns Core's assistants with their
"expose new entities" flag and Core's exposure settings of single entities:
``homeassistant/expose_entity/list`` leaves out what is stored as not exposed,
and no Core command lists the assistants. ``ha_mcp_tools/sensor_options`` has
Core's own ``config__update_entity_settings`` tool check and write a sensor's options:
``config/entity_registry/update`` stores any option unchecked.
``ha_mcp_tools/ui_option_check`` checks those of the other domains, which that
tool does not take, against the choices Core gives the UI's entity settings:
``weather/convertible_units`` and ``number/device_class_convertible_units``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand
from .core_tool import _raised, call_core_tool
from .error_wording import unknown_entity
from .page_host import core_command

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, State
    from homeassistant.helpers.entity_registry import RegistryEntry


def _do_exposure_settings(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{assistants: {id: {expose_new_entities}}, entities: {id: {entity_id,
    settings}}}``.

    Core keeps the settings of an entity without a registry entry under the id
    they were written with, the state's id when there is a state. ``settings``
    is ``None`` for an entity with a state Core stores nothing for; an id with
    neither is left out.
    """
    from homeassistant.components.homeassistant.const import DATA_EXPOSED_ENTITIES
    from homeassistant.components.homeassistant.exposed_entities import (
        KNOWN_ASSISTANTS,
        async_get_entity_settings,
    )
    from homeassistant.exceptions import HomeAssistantError

    exposed = hass.data[DATA_EXPOSED_ENTITIES]
    entities: dict[str, Any] = {}
    for sent in msg["entity_ids"]:
        state = hass.states.get(sent)
        entity_id = state.entity_id if state else sent
        try:
            settings = async_get_entity_settings(hass, entity_id)
        except HomeAssistantError as exc:
            if not unknown_entity(exc):
                raise
            if state is None:
                continue
            settings = None
        entities[sent] = {"entity_id": entity_id, "settings": settings}
    return {
        "assistants": {
            assistant: {
                "expose_new_entities": exposed.async_get_expose_new_entities(assistant)
            }
            for assistant in KNOWN_ASSISTANTS
        },
        "entities": entities,
    }


async def _sensor_options(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The answer of Core's tool to ``options`` for a sensor: it refuses one it
    does not take, or writes them all beside those stored; ``entity_entry`` is
    the entry then. ``registered`` is false for an entity without a registry
    entry, which it refuses too.

    The tool also takes the entry's other settings, so the options are first
    held to the part of its own schema for a sensor's. Of those it does not
    take, one the entry stores already, like the precision Core suggests, may be
    sent back unchanged, and null drops it."""
    import probatio
    from homeassistant.components.config.llm import (
        _SENSOR_OPTIONS,
        UpdateEntitySettingsTool,
    )
    from homeassistant.helpers import entity_registry as er

    # Core's update command lowercases the id it is sent; its tool does not.
    entity_id = msg["entity_id"].lower()
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    stored: dict[str, Any] = dict(entry.options.get("sensor", {})) if entry else {}
    options = {
        key: value
        for key, value in msg["options"].items()
        if key in _SENSOR_OPTIONS
        or key not in stored
        or value not in (None, stored[key])
    }
    dropped = [k for k in stored if k in msg["options"] and msg["options"][k] is None]
    schema = UpdateEntitySettingsTool.parameters.schema.items()
    try:
        probatio.Schema({k: v for k, v in schema if str(k) in _SENSOR_OPTIONS})(options)
    except probatio.Invalid as err:
        ok, answer = False, _raised(err)
    else:
        ok, answer = await call_core_tool(
            hass,
            msg["ha_mcp_context"],
            "config__update_entity_settings",
            {**options, "entity_id": entity_id},
        )
    reply = {"ok": ok, "answer" if ok else "error": answer, "registered": bool(entry)}
    if ok and (saved := registry.async_get(entity_id)):
        left = dict(saved.options.get("sensor", {}))
        if dropped and any(key in left for key in dropped):
            kept = {k: v for k, v in left.items() if k not in dropped}
            saved = registry.async_update_entity_options(
                entity_id, "sensor", kept or None
            )
        reply["entity_entry"] = saved.extended_dict
    return reply


async def _offered(
    hass: HomeAssistant, msg: dict[str, Any], entry: RegistryEntry, state: State
) -> dict[str, list[Any]]:
    """``{option: [values]}``: the choices Core gives the UI's entity settings
    for the options of ``domain``. A weather entity's are its units. A number's
    is the unit, of those of its device class, when the unit it shows is one of
    them: the settings show no choice otherwise. No other domain has any."""
    from homeassistant.const import CONF_UNIT_OF_MEASUREMENT

    context = msg["ha_mcp_context"]
    if msg["domain"] == "weather":
        units = await core_command(hass, context, {"type": "weather/convertible_units"})
        return dict(units["units"])
    device_class = entry.device_class or entry.original_device_class
    shown = state.attributes.get(CONF_UNIT_OF_MEASUREMENT)
    if msg["domain"] != "number" or not device_class or not shown:
        return {}
    units = await core_command(
        hass,
        context,
        {
            "type": "number/device_class_convertible_units",
            "device_class": device_class,
        },
    )
    offered: list[Any] = units["units"]
    return {CONF_UNIT_OF_MEASUREMENT: offered} if shown in offered else {}


def _lock_says(
    hass: HomeAssistant, msg: dict[str, Any]
) -> tuple[list[str], str | None]:
    """The options a lock's own check of a call's code read, and what it says
    against them. A lock that is not loaded or takes no code reads none, and an
    empty code is none to check: the lock would judge its stored one instead."""
    from homeassistant.components.lock.const import DATA_COMPONENT
    from homeassistant.exceptions import ServiceValidationError

    code = msg["options"].get("default_code")
    component = hass.data.get(DATA_COMPONENT)
    lock = component and component.get_entity(msg["entity_id"].lower())
    if msg["domain"] != "lock" or not code or not lock or not lock.code_format:
        return [], None
    try:
        lock.add_default_code({"code": code})
    except ServiceValidationError as err:
        return ["default_code"], str(err)
    return ["default_code"], None


async def _ui_option_check(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{refusal, checked: [keys], save, warning}`` for the options of ``domain``. Where
    the UI's entity settings have choices for them (``_offered``), a value they do
    not offer is refused, and an option they lack, unless the entry already stores
    one by that name. There is no opinion on a domain with none, nor on an entity
    without a state or a registry entry. ``save`` is what to store: Core's update
    replaces the options of a domain, so it holds the stored ones too, as the UI
    sends them back; null drops one and no options at all clear them. ``warning``
    is what a lock says against a default code, which the UI flags beside the
    field but still stores."""
    from homeassistant.helpers import entity_registry as er

    domain = msg["domain"]
    given = {key: value for key, value in msg["options"].items() if value is not None}
    entry = er.async_get(hass).async_get(msg["entity_id"].lower())
    stored: dict[str, Any] = dict(entry.options.get(domain, {})) if entry else {}
    kept = {k: v for k, v in stored.items() if k not in msg["options"]}
    save = {**kept, **given} if msg["options"] else {}
    state = hass.states.get(msg["entity_id"])
    if not given or entry is None or state is None or entry.domain != domain:
        return {"refusal": None, "checked": [], "save": save, "warning": None}

    offered = await _offered(hass, msg, entry, state)
    checked = [key for key in given if key in offered]
    read, warning = _lock_says(hass, msg)
    refused = [
        f"'{key}' cannot be '{given[key]}'. The entity settings offer: "
        + ", ".join(map(str, offered[key]))
        for key in checked
        if given[key] not in offered[key]
    ] + [
        f"The entity settings have no '{key}'. They offer: {', '.join(offered)}"
        for key in given
        if offered and key not in offered and key not in stored
    ]
    return {
        "refusal": "; ".join(refused) or None,
        "checked": checked + read,
        "save": save,
        "warning": warning,
    }


async def _exposure_settings(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    return _do_exposure_settings(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="exposure_settings",
        schema={
            vol.Optional("entity_ids", default=list): [str],
        },
        handler=_exposure_settings,
    ),
    ComponentCommand(
        name="sensor_options",
        schema={
            vol.Required("entity_id"): str,
            vol.Required("options"): dict,
        },
        handler=_sensor_options,
    ),
    ComponentCommand(
        name="ui_option_check",
        schema={
            vol.Required("entity_id"): str,
            vol.Required("domain"): str,
            vol.Required("options"): dict,
        },
        handler=_ui_option_check,
    ),
)
