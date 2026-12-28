"""Search diagnostics for registry accessors that fail with or without a filter.

The component's ``ha_mcp_tools/search`` runs on a real ``hass``. Core's
registries cannot be made to fail, so the one accessor under test is replaced
on the real registry for the duration of the search.
"""

from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import entity_registry as er

from .._component_core import ws_result


async def _search(component_ws: Any, area_filter: str | None) -> dict[str, Any]:
    location = {"area_filter": area_filter} if area_filter else {}
    result: dict[str, Any] = await ws_result(
        component_ws, "ha_mcp_tools/search", search_types=["entity"], **location
    )
    return result


@pytest.mark.parametrize("area_filter", ["Kitchen", None])
async def test_search_reports_failed_registry_lookup(
    hass: HomeAssistant,
    component_ws: Any,
    entity_registry: er.EntityRegistry,
    area_registry: ar.AreaRegistry,
    area_filter: str | None,
) -> None:
    kitchen = area_registry.async_create("Kitchen")
    entry = entity_registry.async_get_or_create(
        "light", "test", "kitchen", suggested_object_id="kitchen"
    )
    entity_registry.async_update_entity(entry.entity_id, area_id=kitchen.id)
    hass.states.async_set("light.kitchen", "on")

    with patch.object(
        entity_registry,
        "async_get",
        side_effect=RuntimeError("registry unavailable"),
    ):
        result = await _search(component_ws, area_filter)

    assert result["partial"] is True
    assert "entity" in result["partial_reason"]
    diagnostic = "location" if area_filter else "entity"
    assert result["diagnostics"][f"{diagnostic}_registries_unavailable"] == 1


@pytest.mark.parametrize("area_filter", ["Kitchen", None])
async def test_missing_registry_entries_are_not_accessor_failures(
    hass: HomeAssistant,
    component_ws: Any,
    area_registry: ar.AreaRegistry,
    area_filter: str | None,
) -> None:
    area_registry.async_create("Kitchen")
    hass.states.async_set("light.kitchen", "on")

    result = await _search(component_ws, area_filter)

    assert result["partial"] is False
    assert result["entity_total_matches"] == (0 if area_filter else 1)
