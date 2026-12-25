"""Every test of an error's wording in the component, each under its source.

Core's error below has no code or type that tells its cases apart, and the
JavaScript engine reports a stopped run only as text.
``scripts/error_wording.py`` refuses a wording test in any other module.
"""

from __future__ import annotations

from homeassistant.exceptions import HomeAssistantError


def unknown_entity(exc: Exception) -> bool:
    """components/homeassistant/exposed_entities.py: async_get_entity_settings
    raises a plain HomeAssistantError("Unknown entity"), the type of its other
    faults."""
    return isinstance(exc, HomeAssistantError) and "unknown entity" in str(exc).lower()


def stopped_at_time_limit(exc: Exception) -> bool:
    """QuickJS's ``InternalError: interrupted``, a JSException like any other:
    the run reached its ``set_time_limit``."""
    return "InternalError: interrupted" in str(exc)
