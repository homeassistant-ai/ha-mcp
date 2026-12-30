"""Core's update entities, for ``ha_mcp_tools/update_entities``.

An update entity's state carries ``supported_features`` as a number whose bits
only Core's ``UpdateEntityFeature`` names, and no state or REST answer says
which integration owns the entity or, for the Supervisor's updates, which kind
it is. This bridge returns every update state, restored ones included, with its
integration, the names of its features read from Core's enum and, for a loaded
hassio entity, the kind Core's own hassio entity class gives it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.components.update import UpdateEntity
    from homeassistant.core import HomeAssistant, State


def _hassio_kind(entity: UpdateEntity) -> str | None:
    from homeassistant.components.hassio import entity as hassio

    kinds = (
        (hassio.HassioCoreEntity, "core"),
        (hassio.HassioOSEntity, "os"),
        (hassio.HassioSupervisorEntity, "supervisor"),
        (hassio.HassioAddonEntity, "addons"),
    )
    return next((kind for cls, kind in kinds if isinstance(entity, cls)), None)


def _row(
    hass: HomeAssistant, state: State, entity: UpdateEntity | None
) -> dict[str, Any]:
    from homeassistant.components.update import UpdateEntityFeature
    from homeassistant.const import ATTR_SUPPORTED_FEATURES
    from homeassistant.helpers import entity_registry as er

    if entity is not None:
        platform: str | None = entity.platform.platform_name
        bits = entity.supported_features
    else:
        entry = er.async_get(hass).async_get(state.entity_id)
        platform = entry.platform if entry is not None else None
        bits = state.attributes.get(ATTR_SUPPORTED_FEATURES, 0)
    supported = UpdateEntityFeature(bits)
    row: dict[str, Any] = {
        "entity_id": state.entity_id,
        "state": state.state,
        "attributes": dict(state.attributes),
        "platform": platform,
        "features": [
            feature.name.lower()
            for feature in UpdateEntityFeature
            if feature.name and feature in supported
        ],
    }
    if entity is not None and platform == "hassio":
        row["hassio_kind"] = _hassio_kind(entity)
    return row


def update_entities(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Every update state, or the one ``entity_id`` names (none when it is not
    an update entity's)."""
    from homeassistant.components.update.const import DATA_COMPONENT, DOMAIN

    component = hass.data.get(DATA_COMPONENT)
    states = hass.states.async_all(DOMAIN)
    if (entity_id := msg.get("entity_id")) is not None:
        states = [s for s in states if s.entity_id == entity_id]
    return {
        "updates": [
            _row(
                hass,
                state,
                component.get_entity(state.entity_id) if component else None,
            )
            for state in states
        ]
    }


async def _update_entities(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The update states and, with ``page``, the Updates page made of the same
    states (``updates_page``)."""
    from homeassistant.components.update import DOMAIN

    from .updates_page import updates_page

    # No await between the two reads: the page is of the states listed.
    states = hass.states.async_all(DOMAIN)
    reply = update_entities(hass, msg)
    if msg.get("page"):
        reply["page"] = await updates_page(hass, msg["ha_mcp_context"], states)
    return reply


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="update_entities",
        schema={
            vol.Exclusive("entity_id", "scope"): str,
            vol.Exclusive("page", "scope"): bool,
        },
        handler=_update_entities,
    ),
)
