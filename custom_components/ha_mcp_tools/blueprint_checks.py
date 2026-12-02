"""Core's verdicts on blueprints that its WebSocket API does not give.

``ha_mcp_tools/blueprint_validate`` runs ``Blueprint.validate()`` on YAML before
it is saved: ``blueprint/import`` reports that check, ``blueprint/save`` skips
it. ``ha_mcp_tools/blueprint_consumers`` lists the entities built on a
blueprint with the lookup the owning integration uses itself to refuse a
delete; ``search/related`` has none for template blueprints.
``ha_mcp_tools/blueprint_domains`` names the domains Core keeps blueprint
stores for, which its WebSocket API does not list.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WS_BLUEPRINT_VALIDATE = "ha_mcp_tools/blueprint_validate"
WS_BLUEPRINT_CONSUMERS = "ha_mcp_tools/blueprint_consumers"
WS_BLUEPRINT_DOMAINS = "ha_mcp_tools/blueprint_domains"
# Advertised by websocket_api's info, named like their commands. Without the
# first a blueprint is saved unchecked; without the second the consumers of a
# template blueprint are unknown; without the third a domain goes unchecked.
CAPABILITIES = ["blueprint_validate", "blueprint_consumers", "blueprint_domains"]


def blueprint_validate(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Core's validation errors for the blueprint in ``msg["yaml"]``.

    Built as ``blueprint/save`` builds it. Text that is no blueprint for the
    domain gets ``None``, the same as a blueprint without errors: the save
    itself reports why it is no blueprint.
    """
    from homeassistant.components.blueprint.models import Blueprint
    from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.util import yaml as yaml_util

    try:
        blueprint = Blueprint(
            cast(dict[str, Any], yaml_util.parse_yaml(msg["yaml"])),
            expected_domain=msg["domain"],
            schema=BLUEPRINT_SCHEMA,
        )
    except HomeAssistantError:
        return {"validation_errors": None}
    return {"validation_errors": blueprint.validate()}


def blueprint_consumers(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The entities built on the blueprint at ``msg["path"]``; ``None`` for a
    domain whose integration has no such lookup."""
    from homeassistant.components.automation import automations_with_blueprint
    from homeassistant.components.script import scripts_with_blueprint
    from homeassistant.components.template.helpers import templates_with_blueprint

    lookups = {
        "automation": automations_with_blueprint,
        "script": scripts_with_blueprint,
        "template": templates_with_blueprint,
    }
    lookup = lookups.get(msg["domain"])
    return {"entity_ids": sorted(lookup(hass, msg["path"])) if lookup else None}


def blueprint_domains(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """The domains Core keeps blueprint stores for: the keys its own
    ``blueprint/*`` commands look a domain up in."""
    from homeassistant.components.blueprint.const import DOMAIN

    return {"domains": sorted(hass.data.get(DOMAIN) or {})}


def command_specs(vol: Any) -> list[tuple[dict[Any, Any], Any, Any]]:
    """The (schema, handler, async prep) rows websocket_api registers."""
    return [
        (
            {
                vol.Required("type"): WS_BLUEPRINT_VALIDATE,
                vol.Required("domain"): str,
                vol.Required("yaml"): str,
            },
            blueprint_validate,
            None,
        ),
        (
            {
                vol.Required("type"): WS_BLUEPRINT_CONSUMERS,
                vol.Required("domain"): str,
                vol.Required("path"): str,
            },
            blueprint_consumers,
            None,
        ),
        ({vol.Required("type"): WS_BLUEPRINT_DOMAINS}, blueprint_domains, None),
    ]
