"""Scene reads Core's API does not serve.

``ha_mcp_tools/scene_config`` returns what Core's own ``scene__get_config`` tool
answers for a loaded scene, with ``secrets.yaml`` values redacted.
``ha_mcp_tools/scene_check`` has Core's scene editor judge one scene's body, so a
refusal comes with the call's other problems and before anything is written.
``ha_mcp_tools/scene_ignored_domains`` returns the scene editor's ignored domains.

The scene editor leaves entities of these domains out of a picked device's
entities and out of its entity picker. The list exists only in the frontend, so
the installed editor is shown for a new scene on a page host (``page_host``) and
the domains are those it hands its entity picker to leave out.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.const import CONF_PLATFORM
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.exceptions import HomeAssistantError

from . import card_definitions as cd
from .component_command import ComponentCommand
from .core_tool import call_core_tool
from .frontend_build import unreadable
from .helper_collections import _INVALID_ERRORS
from .loaded_config import _redacted, _secret_values, yaml_files
from .page_host import HostedPage, nothing_asked

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_SOURCE = "src/panels/config/scene/ha-scene-editor.ts"


def read_ignored_domains(
    build: FrontendBuild, shown: dict[str, Any] | None = None
) -> list[str]:
    """The domains the scene editor of ``build`` has its entity picker leave out;
    ``shown`` is the ``hass`` the editor is given."""
    hass = shown or {"states": {}, "config": {"components": []}, "language": "en"}
    page = HostedPage(build, _SOURCE)
    try:
        route = {"prefix": "/config/scene", "path": "/edit/new"}
        page.show("ha-scene-editor", hass, nothing_asked, scenes=[], route=route)
        try:
            domains = page.handed("ha-entity-picker", "excludeDomains")
        except ValueError as err:
            raise unreadable(_SOURCE, err) from err
    finally:
        page.close()
    if not isinstance(domains, list) or not domains:
        raise unreadable(_SOURCE)
    return domains


async def _scene_ignored_domains(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    shown = {
        "states": {},
        "config": hass.config.as_dict(),
        "language": hass.config.language,
    }
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            domains = await hass.async_add_executor_job(
                read_ignored_domains, build, shown
            )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
    return {"domains": domains}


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
        name="scene_ignored_domains",
        schema={},
        handler=_scene_ignored_domains,
    ),
)
