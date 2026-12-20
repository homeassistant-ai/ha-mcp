"""OAuth callback allowlist commands: oauth_callbacks, oauth_callbacks_update.

The settings panel edits the none-mode callback allowlist (#2427) through these.
The list is an option on the server entry, read per request by the
auto-approve ``/authorize``, so a save applies to the next sign-in without a
reload — which matters because the save arrives through the in-process server
a reload would stop.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from ..component_command import ComponentCommand
from ..const import (
    OPT_ENABLE_WEBHOOK,
    OPT_OAUTH_ALLOW_ANY_CALLBACK,
    OPT_WEBHOOK_AUTH,
    WEBHOOK_AUTH_NONE,
)
from ..oauth_redirect_allowlist import (
    DEFAULT_OAUTH_REDIRECT_ALLOWLIST,
    MAX_OAUTH_CALLBACKS,
    OPT_OAUTH_REDIRECT_ALLOWLIST,
    effective_allowlist,
    normalize_allowlist,
    stored_allowlist,
)
from .system import _find_server_config_entry


def _server_entry_options(hass: HomeAssistant) -> tuple[Any, dict[str, Any]]:
    entry = _find_server_config_entry(hass)
    if entry is None:
        raise HomeAssistantError("no ha_mcp_tools in-process server config entry")
    options = getattr(entry, "options", None)
    return entry, dict(options) if isinstance(options, Mapping) else {}


def _describe(entry: Any, options: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "entry_id": getattr(entry, "entry_id", None),
        "allowlist": effective_allowlist(options),
        "default_allowlist": list(DEFAULT_OAUTH_REDIRECT_ALLOWLIST),
        # Any stored value, even a malformed one, so the panel offers a reset.
        "customized": options.get(OPT_OAUTH_REDIRECT_ALLOWLIST) is not None,
        # Configure's switch that turns the list off; the panel says so.
        "allow_any": bool(options.get(OPT_OAUTH_ALLOW_ANY_CALLBACK)),
        # The list only gates none mode; the panel says so when it is not live.
        "applies": bool(options.get(OPT_ENABLE_WEBHOOK, True))
        and options.get(OPT_WEBHOOK_AUTH, WEBHOOK_AUTH_NONE) == WEBHOOK_AUTH_NONE,
    }


def _do_oauth_callbacks(hass: HomeAssistant, params: dict[str, Any]) -> dict[str, Any]:
    """The allowlist in force on the server entry, and whether it is live."""
    entry, options = _server_entry_options(hass)
    return _describe(entry, options)


async def _oauth_callbacks_update(
    hass: HomeAssistant, msg: dict[str, Any]
) -> dict[str, Any]:
    """Validate and save the list; an invalid entry saves nothing.

    Report invalid entries so the panel can point at them.
    """
    entry, options = _server_entry_options(hass)
    if msg.get("reset"):
        options.pop(OPT_OAUTH_REDIRECT_ALLOWLIST, None)
    elif "allowlist" in msg:
        entries, invalid = normalize_allowlist(msg["allowlist"])
        if invalid:
            return {
                **_describe(entry, options),
                "saved": False,
                "invalid": invalid,
            }
        if len(entries) > MAX_OAUTH_CALLBACKS:
            raise HomeAssistantError(f"List at most {MAX_OAUTH_CALLBACKS} callbacks.")
        if (stored := stored_allowlist(options, entries)) is not None:
            options[OPT_OAUTH_REDIRECT_ALLOWLIST] = stored
    else:
        raise HomeAssistantError("oauth_callbacks_update needs allowlist or reset")
    hass.config_entries.async_update_entry(entry, options=options)
    return {**_describe(entry, options), "saved": True, "invalid": []}


async def _oauth_callbacks(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    return _do_oauth_callbacks(hass, msg)


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="oauth_callbacks",
        schema={},
        handler=_oauth_callbacks,
        capability="oauth_callbacks",
    ),
    ComponentCommand(
        name="oauth_callbacks_update",
        schema={
            vol.Exclusive("allowlist", "change"): [str],
            vol.Exclusive("reset", "change"): True,
        },
        handler=_oauth_callbacks_update,
        capability="oauth_callbacks",
    ),
)
