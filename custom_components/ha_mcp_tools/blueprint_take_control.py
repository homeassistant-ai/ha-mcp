"""The UI's "Take control" of a blueprint automation or script, for
``ha_mcp_tools/blueprint_take_control``.

What the standalone config keeps of the blueprint-backed one is decided only in
the frontend, by the ``_takeControl`` of its automation and script editors. The
installed editor's own method runs here, on a page of that frontend; its
``blueprint/substitute`` request is answered with the rendering the server got
from Core.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError

from . import card_definitions as cd
from . import page_scripts
from .card_page import PAGE_MEMORY, FrontendPage
from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_TAKE_CONTROL_JS = r"""
var __taken = null;
function __takeControl(p) {
  var editor = document.createElement('ha-' + p.domain + '-editor');
  // The editor shows a failure as a toast and keeps the config it had.
  editor.addEventListener('hass-notification', function (event) {
    __taken = { error: String(event.detail.message) };
  });
  // Older editors call Core through hass, newer ones through api.
  editor.hass = editor.api = { callWS: function (message) {
    return message.type === 'blueprint/substitute'
      ? Promise.resolve({ substituted_config: p.substituted_config })
      : Promise.reject(new Error('unexpected ' + message.type));
  } };
  editor.config = p.config;
  editor._takeControl().then(
    function () { __taken = __taken || { config: editor.config }; },
    function (error) { __taken = { error: String(error) }; });
}
function __takenConfig() { return __taken; }
"""


def take_control(
    build: FrontendBuild,
    domain: str,
    config: dict[str, Any],
    substituted_config: dict[str, Any],
) -> dict[str, Any]:
    """What the editor of ``build`` holds after Take control of ``config``."""
    page = FrontendPage(build)
    try:
        source = f"src/panels/config/{domain}/ha-{domain}-editor.ts"
        modules = page._start(
            page_scripts.read_bundled(), {"editor": source}, PAGE_MEMORY
        )
        page._run("eval", _TAKE_CONTROL_JS)
        page._run("require", modules["editor"])
        page._settle_page()
        argument = {
            "domain": domain,
            "config": config,
            "substituted_config": substituted_config,
        }
        page._run("call", {"name": "__takeControl", "argument": argument})
        page._settle_page()
        taken = page._run("call", {"name": "__takenConfig", "argument": None})
    finally:
        page.close()
    if taken is None:
        raise ValueError(f"the {domain} editor did not answer")
    if "error" in taken:
        raise ValueError(taken["error"])
    result: dict[str, Any] = taken["config"]
    return result


async def _blueprint_take_control(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            config = await hass.async_add_executor_job(
                take_control,
                build,
                msg["domain"],
                msg["config"],
                msg["substituted_config"],
            )
    except (ValueError, TimeoutError) as err:
        raise HomeAssistantError(
            "The installed frontend's Take control did not run, so nothing was "
            f"changed: {str(err) or 'it took too long'}"
        ) from err
    return {"config": config}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="blueprint_take_control",
        schema={
            vol.Required("domain"): str,
            vol.Required("config"): dict,
            vol.Required("substituted_config"): dict,
        },
        handler=_blueprint_take_control,
    ),
)
