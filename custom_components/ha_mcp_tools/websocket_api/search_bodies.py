"""The configurations the search matches on, from Core's own tools, and the
editor-owned bodies it returns, read without resolving Home Assistant YAML tags."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from homeassistant.config import AUTOMATION_CONFIG_PATH, SCRIPT_CONFIG_PATH
from homeassistant.core import HomeAssistant

from ..core_tool import call_core_tool_each
from ..yaml_rt import make_yaml, yaml_jsonify

EDITOR_FILES = {"automation": AUTOMATION_CONFIG_PATH, "script": SCRIPT_CONFIG_PATH}


async def configs_from_core(
    hass: HomeAssistant, context: Any, domain: str
) -> dict[str, dict[str, Any]]:
    """Each entity's configuration, as Core's ``<domain>__get_config`` tool
    returns it. One Core refuses, such as a scene from an integration, has none."""
    component = hass.data.get(domain)
    entity_ids = [e.entity_id for e in getattr(component, "entities", ())]
    answers = await call_core_tool_each(
        hass,
        context,
        f"{domain}__get_config",
        [{"entity_id": entity_id} for entity_id in entity_ids],
    )
    return {
        entity_id: answer["config"]
        for entity_id, (ok, answer) in zip(entity_ids, answers, strict=True)
        if ok
    }


def editor_bodies(
    hass: HomeAssistant, domains: list[str]
) -> dict[str, dict[str, dict[str, Any]]]:
    """Index only the requested editor sources. An unreadable source yields no bodies."""
    result: dict[str, dict[str, dict[str, Any]]] = {}
    for domain in domains:
        path = Path(hass.config.path(EDITOR_FILES[domain]))
        try:
            with path.open(encoding="utf-8") as stream:
                document = yaml_jsonify(make_yaml().load(stream))
        except Exception:  # noqa: BLE001
            # A missing, malformed or unsupported file cannot establish a safe body.
            continue
        if domain == "automation" and isinstance(document, list):
            result[domain] = {
                str(item["id"]): item
                for item in document
                if isinstance(item, dict) and "id" in item
            }
        elif domain == "script" and isinstance(document, dict):
            result[domain] = {
                key: item for key, item in document.items() if isinstance(item, dict)
            }
    return result
