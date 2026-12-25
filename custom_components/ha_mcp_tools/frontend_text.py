"""``ha_mcp_tools/frontend_text``: a text of the installed frontend by its key,
so a tool says what Home Assistant's own pages say in the same situation."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import voluptuous as vol

from .component_command import ComponentCommand

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant


def frontend_strings(root: Path, language: str, fragment: str = "") -> dict[str, str]:
    """The texts of one translation file (``fragment``: a panel's, such as
    ``config``) by their keys, English under ``language``'s own."""
    strings: dict[str, str] = {}
    folder = root / "static" / "translations" / fragment
    for lang in dict.fromkeys(("en", language)):
        for path in folder.glob(f"{lang}-*.json"):
            if re.fullmatch(re.escape(lang) + r"-[0-9a-f]+\.json", path.name):
                strings.update(json.loads(path.read_text("utf-8")))
    return strings


def read_text(language: str, key: str, values: dict[str, str]) -> str | None:
    """The text for ``key`` with ``values`` filled in; reads files."""
    import hass_frontend

    panel = re.match(r"ui\.panel\.(\w+)\.", key)
    strings = frontend_strings(
        Path(hass_frontend.where()), language, panel[1] if panel else ""
    )
    text = strings.get(key)
    for name, value in values.items():
        text = text and text.replace(f"{{{name}}}", value)
    return text


async def async_disabled_note(hass: HomeAssistant, entity_id: str) -> str:
    """What the entity's dialog says of a disabled entity."""
    key = "ui.dialogs.entity_registry.editor.entity_disabled"
    text = await hass.async_add_executor_job(read_text, hass.config.language, key, {})
    return f"{entity_id}: {text or 'entity_disabled'}"


async def _frontend_text(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    text = await hass.async_add_executor_job(
        read_text, hass.config.language, msg["key"], msg["values"]
    )
    return {"text": text}


COMMANDS: tuple[ComponentCommand, ...] = (
    ComponentCommand(
        name="frontend_text",
        schema={
            vol.Required("key"): str,
            vol.Optional("values", default=dict): {str: str},
        },
        handler=_frontend_text,
    ),
)
