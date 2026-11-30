"""Search registry names with Core's own name search, in process.

Core's search integration lists each type's items and ranks them with
``llm.rank_name_match`` (``homeassistant/components/search/llm.py``). This
command runs those functions directly, never through Core's LLM API.
"""

from typing import Any

import voluptuous as vol
from homeassistant.components.search import llm as core_search
from homeassistant.core import HomeAssistant


def _search(hass: HomeAssistant, msg: dict[str, Any]) -> dict[str, Any]:
    # The builders take include_disabled from 2026.12; 2026.11's typing lacks it.
    items: dict[str, Any] = core_search._ITEMS
    registry_type = msg["registry_type"]
    if registry_type != "all" and registry_type not in items:
        return {"invalid_type": registry_type, "types": ["all", *items]}
    offset = msg["offset"]
    matches: dict[str, Any] = {}
    for type_ in items if registry_type == "all" else [registry_type]:
        total, results = core_search._search(
            items[type_](hass, msg["include_disabled"]), msg["query"].casefold(), offset
        )
        if not total:
            continue
        group: dict[str, Any] = {
            "total": total,
            "results": [{"id": key, "name": name} for key, name in results.items()],
        }
        if offset + len(results) < total:
            group["next_offset"] = offset + len(results)
        matches[type_] = group
    return {"registry_matches": matches}


def command_specs() -> list[tuple[dict[Any, Any], Any, Any]]:
    """Core's types are checked against its own item table, not a copy."""
    schema = {
        vol.Required("type"): "ha_mcp_tools/registry_name_search",
        vol.Required("registry_type"): str,
        vol.Required("query"): vol.All(str, vol.Length(min=1)),
        vol.Optional("offset", default=0): vol.All(int, vol.Range(min=0)),
        vol.Optional("include_disabled", default=False): bool,
    }
    return [(schema, _search, None)]
