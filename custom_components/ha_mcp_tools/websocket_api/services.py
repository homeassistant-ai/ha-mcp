"""The ``services_list`` read command."""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant

from ..component_command import ComponentCommand
from .registry import (
    _substrate_unavailable,
)

# All ws_* modules log through the websocket_api logger, so one logger
# setting covers the whole command surface.
_LOGGER = logging.getLogger(__package__)


# =============================================================================
# ha_mcp_tools/services_list
# =============================================================================
def _do_services_list(
    hass: HomeAssistant,
    params: dict[str, Any],
    *,
    descriptions: Mapping[str, Any] | None = None,
    translations: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Reshape the service catalog to the REST ``/api/services`` list.

    ``descriptions`` (``async_get_all_descriptions`` — ``{domain: {service:
    desc}}``) and ``translations`` (``async_get_translations`` for the ``services``
    category) are loaded off the loop by :func:`_services_list_prep`, which also
    applies the ``domain`` filter.

    Core's ``description_placeholders`` are filled into the translations and the
    descriptions' own texts here, and left out, so that no reader fills them again.
    """
    from homeassistant.helpers.llm import substitute_translation_placeholders

    descriptions = descriptions or {}
    translations = translations or {}

    services: list[dict[str, Any]] = []
    # Core's placeholders by the service's translation prefix.
    placeholders: dict[str, Mapping[str, Any]] = {}
    for domain, domain_services in descriptions.items():
        services_map = (
            dict(domain_services) if isinstance(domain_services, Mapping) else {}
        )
        for service, described in services_map.items():
            if values := described.get("description_placeholders"):
                services_map[service] = _fill_texts(
                    f"{domain}.{service}", described, values
                )
                placeholders[f"component.{domain}.services.{service}"] = values
        services.append({"domain": domain, "services": services_map})

    return {
        "services": services,
        "translations": {
            key: substitute_translation_placeholders(
                text, placeholders.get(".".join(key.split(".")[:4]))
            )
            for key, text in translations.items()
        },
    }


def _fill_texts(
    action_id: str, described: Mapping[str, Any], placeholders: Mapping[str, Any]
) -> dict[str, Any]:
    """A service's, section's or field's description with its texts filled."""
    from homeassistant.components.homeassistant.llm import _describe_action

    # Render each node separately. Core's action search otherwise flattens
    # sections and drops field names. Translations are served separately.
    texts = {k: v for k, v in described.items() if isinstance(v, str)}
    rendered = _describe_action(
        action_id, {**texts, "fields": {}, "description_placeholders": placeholders}, {}
    )
    filled = {k: v for k, v in described.items() if k != "description_placeholders"}
    filled.update(
        {
            key: value
            for key, value in rendered.items()
            if key != "action" and key in texts and isinstance(value, str)
        }
    )
    if isinstance(fields := filled.get("fields"), Mapping):
        filled["fields"] = {
            # Core accepts a section's field without a value.
            name: _fill_texts(action_id, field, placeholders)
            if isinstance(field, Mapping)
            else field
            for name, field in fields.items()
        }
    return filled


async def _services_list_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Async pre-step for ``services_list``: load descriptions + translations off-loop.

    Both ``async_get_all_descriptions`` and ``async_get_translations`` await
    (translation loads touch the filesystem / integration setup), so they run in
    the prep via the seam wrappers below and :func:`_do_services_list` stays a pure
    reshape.
    """
    language = (
        msg.get("language")
        or getattr(getattr(hass, "config", None), "language", None)
        or "en"
    )
    descriptions = await _fetch_service_descriptions(hass)
    if domain := msg.get("domain"):
        descriptions = {d: s for d, s in descriptions.items() if d == domain}
    translations = await _fetch_service_translations(hass, language, descriptions)
    return {"descriptions": descriptions, "translations": translations}


async def _fetch_service_descriptions(hass: HomeAssistant) -> Mapping[str, Any]:
    """core ``async_get_all_descriptions(hass)``; function-local import test seam.

    A non-``Mapping`` return is core drift, NOT an empty catalog: RAISE
    ``HomeAssistantError`` rather than serving a well-formed empty catalog the
    server would trust as authoritative. A raising ``async_get_all_descriptions``
    already propagates the same way.
    """
    from homeassistant.helpers.service import async_get_all_descriptions

    result = await async_get_all_descriptions(hass)
    if not isinstance(result, Mapping):
        raise _substrate_unavailable("service descriptions")
    return result


async def _fetch_service_translations(
    hass: HomeAssistant, language: str, domains: Iterable[str]
) -> Mapping[str, Any]:
    """core ``async_get_translations`` of the ``services`` category; test seam.

    Fails soft (empty map) so a translation-load failure degrades to the untranslated
    service list rather than failing the whole command.
    """
    from homeassistant.helpers.translation import async_get_translations

    try:
        result = await async_get_translations(hass, language, "services", domains)
    except Exception:  # translations are additive; degrade to none on any error
        _LOGGER.warning(
            "services_list: could not load service translations; "
            "continuing without them",
            exc_info=True,
        )
        return {}
    if isinstance(result, Mapping):
        return result
    # Same visibility as the failure above: discarding the catalog leaves the
    # service list untranslated, and the type is the only useful clue. Kept in
    # step with the mirrored seam in config_flow.
    _LOGGER.warning(
        "services_list: ignoring the %s service translations: expected a "
        "Mapping, got %s",
        language,
        type(result).__name__,
    )
    return {}


async def _services_list(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_services_list(hass, msg, **await _services_list_prep(hass, msg))


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="services_list",
        schema={
            vol.Optional("domain"): vol.Any(str, None),
            # Omission selects the instance language.
            vol.Optional("language"): str,
        },
        handler=_services_list,
    ),
)
