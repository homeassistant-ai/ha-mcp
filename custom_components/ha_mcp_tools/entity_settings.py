"""What Core stores and accepts for an entity's settings, read in process.

``ha_mcp_tools/exposure_settings`` returns Core's assistants with their
"expose new entities" flag and Core's exposure settings of single entities:
``homeassistant/expose_entity/list`` leaves out what is stored as not exposed,
and no Core command lists the assistants. ``ha_mcp_tools/sensor_option_check``
runs the checks of Core's ``config__update_entity_settings`` LLM tool without
writing: the tool writes in the same call and merges the options, while
``config/entity_registry/update`` replaces them and checks none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand
from .error_wording import unknown_entity

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def _do_exposure_settings(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{assistants: {id: {expose_new_entities}}, entities: {id: {entity_id,
    settings}}}``.

    Core keeps the settings of an entity without a registry entry under the id
    they were written with, the state's id when there is a state. ``settings``
    is ``None`` for an entity with a state Core stores nothing for; an id with
    neither is left out.
    """
    from homeassistant.components.homeassistant.exposed_entities import (
        DATA_EXPOSED_ENTITIES,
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


def _do_sensor_option_check(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{refusal: <Core's text> | None}`` for the ``sensor`` options Core's tool
    takes; it has no opinion on any other key, nor on an entity without a
    registry entry, whose update Core refuses."""
    import probatio
    from homeassistant.components.config.llm import (
        _SENSOR_OPTIONS,
        UpdateEntitySettingsTool,
        _check_sensor_options,
    )
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.helpers import entity_registry as er

    given = {
        key: msg["options"][key] for key in _SENSOR_OPTIONS if key in msg["options"]
    }
    # Core's update command lowercases the id it is sent.
    entry = er.async_get(hass).async_get(msg["entity_id"].lower())
    if not given or entry is None:
        return {"refusal": None}
    try:
        UpdateEntitySettingsTool.parameters({"entity_id": entry.entity_id, **given})
        _check_sensor_options(hass, entry, given)
    except (HomeAssistantError, probatio.Invalid) as err:
        return {"refusal": str(err)}
    return {"refusal": None}


async def _exposure_settings(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    return _do_exposure_settings(hass, msg)


async def _sensor_option_check(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    return _do_sensor_option_check(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="exposure_settings",
        schema={
            vol.Optional("entity_ids", default=list): [str],
        },
        handler=_exposure_settings,
        capability="exposure_settings",
    ),
    ComponentCommand(
        name="sensor_option_check",
        schema={
            vol.Required("entity_id"): str,
            vol.Required("options"): dict,
        },
        handler=_sensor_option_check,
        capability="sensor_option_check",
    ),
)
