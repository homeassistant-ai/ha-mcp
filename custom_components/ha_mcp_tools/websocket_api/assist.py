"""Assist exposure lookups of the visibility filter."""

from __future__ import annotations

import logging
from collections.abc import Mapping

from homeassistant.core import HomeAssistant

# All ws_* modules log through the websocket_api logger, so one logger
# setting covers the whole command surface.
_LOGGER = logging.getLogger(__package__)


def _assist_should_expose(hass: HomeAssistant, entity_id: str) -> bool:
    """Whether ``entity_id`` is exposed to the ``conversation`` assistant.

    Core's ``ExposedEntities.async_get_should_expose``: the stored setting, else
    the default, without storing it (``async_should_expose`` would write the
    default for every entity a search looks at). Fails OPEN (returns ``True``,
    do not hide) on any error, matching the resolver's "skip the Assist
    dimension when its data is unavailable" behaviour.
    """
    from homeassistant.components.homeassistant.exposed_entities import (
        DATA_EXPOSED_ENTITIES,
    )

    try:
        return bool(
            hass.data[DATA_EXPOSED_ENTITIES].async_get_should_expose(
                "conversation", entity_id
            )
        )
    except Exception:  # noqa: BLE001  # fail open (do not hide) on any error, mirroring the resolver
        return True


def _assist_exposure_available(hass: HomeAssistant) -> bool:
    """Whether core's Assist exposure machinery can be consulted for this request.

    The resolver emits ``_ASSIST_UNAVAILABLE_WARNING`` when its expose-list fetch
    fails wholesale; the component's analog is core's ``async_should_expose`` being
    unavailable — it reads ``hass.data[DATA_EXPOSED_ENTITIES]`` and raises when the
    exposed_entities store isn't set up (``_assist_should_expose`` then fails open
    per entity, hiding nothing but warning about nothing either). Probing the store
    once lets the caller skip the Assist dimension AND surface the resolver-parity
    degradation warning instead of degrading silently. Imported lazily.
    """
    try:
        from homeassistant.components.homeassistant.exposed_entities import (
            DATA_EXPOSED_ENTITIES,
        )
    except Exception:
        _LOGGER.warning("Assist exposure support import failed", exc_info=True)
        return False
    data = getattr(hass, "data", None)
    return isinstance(data, Mapping) and DATA_EXPOSED_ENTITIES in data
