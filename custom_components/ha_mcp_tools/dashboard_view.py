"""Save or delete one view of a dashboard with Core's own dashboard tools.

Core compares the view's ``config_version`` and replaces the loaded config
without yielding in between, so no other save gets in before that. It holds no
lock: persistence comes after, and a later save of the whole dashboard still
overwrites the view.
"""

from __future__ import annotations

import json
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.file import WriteError
from homeassistant.util.json import SerializationError

from .component_command import ComponentCommand
from .core_tool import call_core_tool, llm_context
from .dashboard_edit import _card_warnings, async_read_back, unverified_warnings

if TYPE_CHECKING:
    from homeassistant.core import Context, HomeAssistant

_LOGGER = logging.getLogger(__name__)

_TOOLS = {
    "save": "lovelace__save_dashboard_view",
    "delete": "lovelace__delete_dashboard_view",
}
# What Core's store raises once the loaded config is already replaced.
_NOT_PERSISTED = {WriteError.__name__, SerializationError.__name__}


async def _offers(hass: HomeAssistant, context: Context, tool: str) -> bool:
    """Whether this Core has ``tool``; True when its API cannot be asked, so
    that Core's error for the call stands on its own."""
    from homeassistant.helpers import llm

    try:
        api = await llm.async_get_api(
            hass, llm.LLM_API_HOME_ASSISTANT, llm_context(hass, context)
        )
    except HomeAssistantError:
        return True
    return any(offered.name == tool for offered in api.tools)


async def _dashboard_view_edit(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Core's answer with the saved dashboard read back beside it, or Core's
    refusal with whether the write happened (None: unknown)."""
    tool, args, context = _TOOLS[msg["action"]], msg["args"], msg["ha_mcp_context"]
    ok, answer = await call_core_tool(hass, context, tool, args)
    if not ok:
        return {
            "ok": False,
            "error": answer,
            "offered": await _offers(hass, context, tool),
            "write_committed": None if answer["error"] in _NOT_PERSISTED else False,
        }
    saved = {"ok": True, "answer": answer, "write_committed": True}
    try:
        config, config_hash = await async_read_back(hass, args["url_path"])
    except Exception:
        _LOGGER.warning("Unable to read the saved dashboard back", exc_info=True)
        view = args.get("view_config")
        known = {"views": [json.loads(view)] if view else []}
        return {
            **saved,
            "config": None,
            "config_hash": None,
            "post_write_verified": False,
            **await unverified_warnings(hass, known, msg),
        }
    return {
        **saved,
        "config": config,
        "config_hash": config_hash,
        "post_write_verified": True,
        **await _card_warnings(hass, config, msg),
    }


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="dashboard_view_edit",
        schema={
            vol.Required("action"): vol.In(_TOOLS),
            vol.Required("args"): dict,
            vol.Optional("card_check_hold_minutes"): vol.All(
                int, vol.Range(min=0, max=60)
            ),
            vol.Optional("check_cards"): bool,
        },
        handler=_dashboard_view_edit,
    ),
)
