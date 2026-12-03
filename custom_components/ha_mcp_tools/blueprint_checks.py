"""Core's answers about blueprints that its WebSocket API does not give.

``ha_mcp_tools/blueprint_validate`` runs ``Blueprint.validate()`` on YAML before
it is saved: ``blueprint/import`` reports that check, ``blueprint/save`` skips
it. ``ha_mcp_tools/blueprint_consumers`` lists the entities built on a
blueprint with the lookup the owning integration uses itself to refuse a
delete; ``search/related`` has none for template blueprints.
``ha_mcp_tools/blueprint_domains`` names the domains Core keeps blueprint
stores for, which its WebSocket API does not list. ``ha_mcp_tools/blueprint_yaml``
returns a blueprint as Core has loaded it, as Core's own
``blueprint__get_blueprint`` LLM tool does; its WebSocket API returns no
installed blueprint's body.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

WS_BLUEPRINT_VALIDATE = "ha_mcp_tools/blueprint_validate"
WS_BLUEPRINT_CONSUMERS = "ha_mcp_tools/blueprint_consumers"
WS_BLUEPRINT_DOMAINS = "ha_mcp_tools/blueprint_domains"
WS_BLUEPRINT_YAML = "ha_mcp_tools/blueprint_yaml"
# Advertised by websocket_api's info, named like their commands. Without the
# first a blueprint is saved unchecked; without the second the consumers of a
# template blueprint are unknown; without the third a domain goes unchecked;
# without the fourth ``get`` reads the blueprint's file or re-downloads its
# source_url, either of which can differ from the blueprint Core runs.
CAPABILITIES = [
    "blueprint_validate",
    "blueprint_consumers",
    "blueprint_domains",
    "blueprint_yaml",
]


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


async def _blueprint_yaml_prep(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """The blueprint at ``msg["path"]`` as Core has loaded it, read as
    ``blueprint__get_blueprint`` reads it: only a path Core lists, so none
    leaves the blueprint folder."""
    from homeassistant.components.blueprint.const import DOMAIN
    from homeassistant.components.blueprint.models import Blueprint

    store = (hass.data.get(DOMAIN) or {}).get(msg["domain"])
    if store is None:
        return {"text": None}
    value = (await store.async_get_blueprints()).get(msg["path"])
    # Core's re-dump of what it loaded: ``!input`` kept; comments dropped,
    # ``!include`` inlined and ``!env_var`` resolved as its loader read them (a
    # ``!secret`` fails the load). Core's ``blueprint/save`` writes the same.
    return {"text": value.yaml() if isinstance(value, Blueprint) else None}


def blueprint_yaml(
    hass: HomeAssistant, msg: dict[str, Any], *, text: str | None
) -> dict[str, Any]:
    """``None`` for a domain without a store, an unlisted path, or a
    blueprint Core could not load."""
    return {"yaml": text}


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
        (
            {
                vol.Required("type"): WS_BLUEPRINT_YAML,
                vol.Required("domain"): str,
                vol.Required("path"): str,
            },
            blueprint_yaml,
            _blueprint_yaml_prep,
        ),
    ]
