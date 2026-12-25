"""The UI's "Take control" of a blueprint automation or script, for
``ha_mcp_tools/blueprint_take_control``.

What the standalone config keeps of the blueprint-backed one is decided only in
the frontend's automation and script editors. The installed editor is shown on a
page host (``page_host``) with the config, and "Take control" is picked from its
menu; its ``blueprint/substitute`` request is answered with the rendering the
server got from Core.
"""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError

from . import card_definitions as cd
from .component_command import ComponentCommand
from .page_host import HostedPage, nothing_asked

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from .frontend_build import FrontendBuild

_TAKE_CONTROL_JS = r"""
var __failed = null;
function __edit(config) { __page.config = config; }
function __takeControl() {
  var item = __all(__page.shadowRoot, 'ha-dropdown-item').filter(function (entry) {
    return entry.getAttribute('value') === 'take_control'; })[0];
  if (!item) throw new Error('the editor offers no Take control for this config');
  // The editor shows a failure as a toast and keeps the config it had.
  __page.addEventListener('hass-notification', function (event) {
    __failed = String(event.detail.message); });
  item.parentNode.dispatchEvent(new CustomEvent('wa-select',
    { detail: { item: { value: 'take_control' } } }));
}
function __taken() {
  if (__failed) return { error: __failed };
  return 'use_blueprint' in __page.config ? null : { config: __page.config };
}
"""


def take_control(
    build: FrontendBuild,
    domain: str,
    config: dict[str, Any],
    substituted_config: dict[str, Any],
    shown: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """What the editor of ``build`` holds after Take control of ``config``;
    ``shown`` is the ``hass`` it is given."""

    def answer(sent: str) -> str:
        if json.loads(sent)["type"] == "blueprint/substitute":
            reply = {"substituted_config": substituted_config}
            return json.dumps({"result": reply, "events": []})
        # The editor shows more than is read here (categories, the blueprints).
        return nothing_asked(sent)

    page = HostedPage(build, f"src/panels/config/{domain}/ha-{domain}-editor.ts")
    try:
        page.load(_TAKE_CONTROL_JS)
        hass = shown or {"states": {}, "config": {"components": []}, "language": "en"}
        page.show(f"ha-{domain}-editor", hass, answer)
        # Without an id the editor starts a new config; this one replaces it.
        page.call("__edit", config)
        page.settle()
        page.call("__takeControl")
        page.settle()
        taken = page.call("__taken")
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
    shown = {
        "states": {},
        "config": hass.config.as_dict(),
        "language": hass.config.language,
    }
    try:
        async with asyncio.timeout(cd.CARD_WORK_SECONDS):
            build = await cd.async_frontend_build(hass)
            config = await hass.async_add_executor_job(
                take_control,
                build,
                msg["domain"],
                msg["config"],
                msg["substituted_config"],
                shown,
            )
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err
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
