"""Stored automations, scripts and scenes, through Core's own config editor.

Core's config API and its LLM tools read and save through the editor each of
these integrations offers (``async_get_config_editor``). It compares the version
the caller read with what is stored and writes under one lock, and returns the
reload a save starts, which is waited for here.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Any

import voluptuous as vol
from homeassistant.const import CONF_ID
from homeassistant.core import DOMAIN as HOMEASSISTANT_DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.validation_errors import (
    ValidationErrors,
    validation_errors_as_dicts,
)

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

# The platform Core registers each domain's stored items under.
_PLATFORMS = {
    "automation": "automation",
    "script": "script",
    "scene": HOMEASSISTANT_DOMAIN,
}
RELOAD_TIMEOUT_S = 10


def _editor(hass: HomeAssistant, domain: str) -> Any:
    """Core's editor of the domain. None on Core 2026.12, which has none: that
    case (``editor: False`` in the answer) is only for the 2027.1 beta, remove
    it once 2027.1 is released."""
    from homeassistant.components import automation, scene, script

    module = {"automation": automation, "script": script, "scene": scene}[domain]
    get = getattr(module, "async_get_config_editor", None)
    return get(hass) if get is not None else None


async def _stored(editor: Any, key: str) -> dict[str, Any] | None:
    """The item as stored with Core's version of it; None when there is none."""
    from homeassistant.helpers.config_editor import config_hash

    config = await editor.async_get(key)
    if config is None:
        return None
    return {"config": config, "config_version": config_hash(config)}


def _wrote(stored: dict[str, Any], key: str, config: dict[str, Any]) -> bool:
    """Whether ``stored`` is what the save of ``config`` wrote. A save that was
    waiting for Core's lock writes before the read after it; Core stores an
    item of a list with its id."""
    return {**stored, CONF_ID: key} == {**config, CONF_ID: key}


async def _changed(editor: Any, key: str, version: str | None) -> bool:
    """Whether a refused edit named another version than the one stored."""
    if version is None:
        return False
    stored = await _stored(editor, key)
    return stored is None or stored["config_version"] != version


async def _reload_error(reload: asyncio.Task[None]) -> str | None:
    """Why the reload a save started did not load it; None once it has."""
    done, _ = await asyncio.wait([reload], timeout=RELOAD_TIMEOUT_S)
    if not done:
        return f"not finished after {RELOAD_TIMEOUT_S} seconds"
    if (err := reload.exception()) is not None:
        _LOGGER.warning("The reload after a saved config failed", exc_info=err)
        return str(err) or type(err).__name__
    return None


async def _save(
    hass: HomeAssistant, editor: Any, msg: dict[str, Any]
) -> dict[str, Any]:
    import probatio
    from homeassistant.helpers.config_editor import InvalidConfigKey

    domain, key, version = msg["domain"], msg["key"], msg.get("config_version")
    try:
        reload = await editor.async_save(key, msg["config"], expected_hash=version)
    except InvalidConfigKey as err:
        return {"invalid_key": str(err)}
    except (probatio.Invalid, ValidationErrors) as err:
        return {"invalid": str(err), "errors": validation_errors_as_dicts(err)}
    except HomeAssistantError as err:
        if await _changed(editor, key, version):
            return {"changed": str(err)}
        raise
    # Read before the wait for the reload: a later read could find another save.
    saved = await _stored(editor, key)
    if saved is not None and not _wrote(saved["config"], key, msg["config"]):
        saved = None
    return {
        "saved": saved,
        "reload_error": await _reload_error(reload),
        "entity_id": er.async_get(hass).async_get_entity_id(
            domain, _PLATFORMS[domain], key
        ),
    }


async def _delete(editor: Any, msg: dict[str, Any]) -> dict[str, Any]:
    key, version = msg["key"], msg.get("config_version")
    try:
        deleted = await editor.async_delete(key, expected_hash=version)
    except HomeAssistantError as err:
        if version is not None and await _stored(editor, key) is None:
            # Core refuses a version of an item it does not store (one defined
            # in other YAML, say) as changed: answer as without a version.
            return {"deleted": None}
        if await _changed(editor, key, version):
            return {"changed": str(err)}
        raise
    return {"deleted": deleted}


async def _config_editor(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    if (editor := _editor(hass, msg["domain"])) is None:
        return {"editor": False}
    match msg["action"]:
        case "save":
            answer = await _save(hass, editor, msg)
        case "delete":
            answer = await _delete(editor, msg)
        case _:
            answer = {"stored": await _stored(editor, msg["key"])}
    return {"editor": True, **answer}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="config_editor",
        schema={
            vol.Required("action"): vol.In(("read", "save", "delete")),
            vol.Required("domain"): vol.In(tuple(_PLATFORMS)),
            vol.Required("key"): str,
            vol.Optional("config"): dict,
            vol.Optional("config_version"): str,
        },
        handler=_config_editor,
    ),
)
