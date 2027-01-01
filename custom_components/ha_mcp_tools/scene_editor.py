"""Scene reads Core's API does not serve.

``ha_mcp_tools/scene_config`` returns what Core's own ``scene__get_config`` tool
answers for a loaded scene, with ``secrets.yaml`` values redacted.
``ha_mcp_tools/scene_check`` has Core's scene editor judge one scene's body, so a
refusal comes with the call's other problems and before anything is written.
``ha_mcp_tools/scene_device_entities`` returns, for each device, the entities a
scene can hold: those Core's own target expansion gives for the device (an
action on it reaches them), in a domain Core restores when a scene is activated
(one with a ``reproduce_state`` platform, which Core's API does not serve).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.const import ATTR_DEVICE_ID, CONF_PLATFORM
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.core import split_entity_id
from homeassistant.helpers import target
from homeassistant.loader import IntegrationNotFound, async_get_integration

from .component_command import ComponentCommand
from .core_tool import call_core_tool
from .helper_collections import _INVALID_ERRORS
from .loaded_config import _redacted, _secret_values, yaml_files

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


async def _restores(hass: HomeAssistant, domain: str) -> bool:
    """Whether Core restores ``domain``'s entities when a scene is activated."""
    try:
        integration = await async_get_integration(hass, domain)
    except IntegrationNotFound:
        return False
    return bool(integration.platforms_exists(("reproduce_state",)))


async def _scene_device_entities(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """``{devices: {device_id: [entity_id, ...]}}``; ``None`` for a device Core
    does not know."""
    devices: dict[str, list[str] | None] = {}
    for device_id in msg["device_ids"]:
        selected = target.async_extract_referenced_entity_ids(
            hass, target.TargetSelection({ATTR_DEVICE_ID: [device_id]})
        )
        if selected.missing_devices:
            devices[device_id] = None
            continue
        devices[device_id] = [
            entity_id
            for entity_id in sorted(selected.indirectly_referenced)
            if await _restores(hass, split_entity_id(entity_id)[0])
        ]
    return {"devices": devices}


async def _scene_check(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """Core's judgement (``{ok, error?}``, as ``core_tool`` gives one) of a body
    before it is written."""
    from homeassistant.components import scene

    config = msg["config"]
    try:
        if (editor := getattr(scene, "async_get_config_editor", None)) is not None:
            # The editor Core's config API and its own scene tools save through.
            await editor(hass).async_validate(hass, "", config)
        else:
            _check_before_2027_1(config)
    except _INVALID_ERRORS as err:
        error = {"error": type(err).__name__, "error_text": str(err)}
        return {"ok": False, "error": error}
    return {"ok": True, "answer": {}}


def _check_before_2027_1(config: dict[str, Any]) -> None:
    """Core 2026.12 has no scene editor, and its config API stores a whole
    ``platform`` stanza; any other body it refuses is left to its own answer.
    Only for the 2027.1 beta: remove once 2027.1 is released."""
    from homeassistant.components.homeassistant.scene import PLATFORM_SCHEMA
    from homeassistant.components.scene import PLATFORM_SCHEMA as VIEW_SCHEMA
    from homeassistant.components.scene import STATES

    try:
        VIEW_SCHEMA(config)
    except _INVALID_ERRORS:
        return
    PLATFORM_SCHEMA({CONF_PLATFORM: HOMEASSISTANT_DOMAIN, STATES: config})


async def _scene_config(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    """``{config, scrub_degraded}``, or ``{refusal}`` in Core's words."""
    ok, answer = await call_core_tool(
        hass,
        msg["ha_mcp_context"],
        "scene__get_config",
        {"entity_id": msg["entity_id"]},
    )
    if not ok:
        return {"refusal": answer.get("error_text") or answer["error"]}
    # Includes the values read when Core loaded the scene: those stay redacted
    # when secrets.yaml can no longer be read. A key can be a secret too.
    files = await yaml_files(hass)
    secrets, unread = await _secret_values(hass, files)
    return {
        "config": _redacted(answer["config"], secrets),
        # A secrets.yaml, or the YAML that names them, could not be read: a
        # secret the component never read may not be redacted.
        "scrub_degraded": unread or not files,
    }


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="scene_config",
        schema={vol.Required("entity_id"): str},
        handler=_scene_config,
    ),
    ComponentCommand(
        name="scene_check",
        schema={vol.Required("config"): dict},
        handler=_scene_check,
    ),
    ComponentCommand(
        name="scene_device_entities",
        schema={vol.Required("device_ids"): [str]},
        handler=_scene_device_entities,
    ),
)
