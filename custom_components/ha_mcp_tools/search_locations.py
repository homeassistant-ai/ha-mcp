"""Resolve search locations from live registries without a server dependency.

Core's intent helpers decide which area or floor a name means, and its related
search which entities are in it.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.search import ItemType, Searcher
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import entity_sources
from homeassistant.helpers.intent import find_areas, find_floors


@dataclass
class SearchLocation:
    """A location's entities and the evidence needed to interpret incomplete matches."""

    entity_ids: set[str]
    area_names: list[str]
    warnings: list[str]
    unavailable: list[str]

    def add_unavailable(self, names: set[str]) -> None:
        """Record registry failures discovered while applying the filter."""
        added = sorted(names.difference(self.unavailable))
        if not added:
            return
        self.unavailable.extend(added)
        self.warnings.append(
            "Location filtering is incomplete: unavailable "
            f"{', '.join(added)} registry data; matches may be missing."
        )


def add_location_metadata(
    result: dict[str, Any], location: SearchLocation | None
) -> dict[str, Any]:
    """Attach resolution evidence without hiding another surface's degradation."""
    if location is None:
        return result
    result["area_names"] = location.area_names
    if location.warnings:
        result.setdefault("warnings", []).extend(location.warnings)
    if location.unavailable:
        result["partial"] = True
        reason = "Location registry data unavailable: " + ", ".join(
            location.unavailable
        )
        result["partial_reason"] = " ; ".join(
            part for part in (result.get("partial_reason"), reason) if part
        )
        result.setdefault("diagnostics", {})["location_registries_unavailable"] = len(
            location.unavailable
        )
    return result


def add_registry_failures(
    location: SearchLocation | None,
    names: set[str],
    diagnostics: dict[str, int],
    partial_reasons: list[str],
) -> None:
    """Report accessor failures for filtered and unfiltered entity searches."""
    if location is not None:
        location.add_unavailable(names)
    elif names:
        partial_reasons.append(
            "Entity search registry data unavailable: " + ", ".join(sorted(names))
        )
        diagnostics["entity_registries_unavailable"] = len(names)


def related(
    hass: HomeAssistant, items: Iterable[tuple[ItemType, str]]
) -> dict[str, set[str]]:
    """What Core's ``search/related`` gives for all ``items`` together, disabled
    entities included, as Settings > Entities asks for it."""
    searcher = Searcher(hass, entity_sources(hass), include_disabled_entities=True)
    found: dict[str, set[str]] = {}
    for kind, item_id in items:
        found = searcher.async_search(kind, item_id)
    return found


def warn_unknown(warnings: list[str], what: str, value: str) -> None:
    """Say that a filter value names nothing Home Assistant knows."""
    warnings.append(f"No {what}: '{value}'.")


def resolve_search_location(
    hass: HomeAssistant, view: Any, query: str
) -> SearchLocation:
    """Resolve an area or floor once for the entire search result window."""
    # Core's lookup ignores case in a name but not in an id.
    normalized = query.strip().lower()
    areas, found_areas, areas_available = _entries(view.area, "area", normalized)
    _floors, found_floors, floors_available = _entries(view.floor, "floor", normalized)
    unavailable = [
        name
        for name, available in (
            ("area", areas_available),
            ("floor", floors_available),
            ("entity", view.entity is not None),
            ("device", view.device is not None),
        )
        if not available
    ]
    warnings: list[str] = []
    if found_areas and found_floors:
        warnings = [
            f"'{query}' matches both an area and a floor; the exact area match was used."
        ]
    elif not (found_areas or found_floors) and areas_available and floors_available:
        warn_unknown(warnings, "area or floor has this ID, name or alias", query)
    found: dict[str, set[str]] = {}
    # Core's search reads these three itself.
    if areas_available and view.entity is not None and view.device is not None:
        found = related(
            hass,
            [(ItemType.AREA, area_id) for area_id in found_areas]
            or [(ItemType.FLOOR, floor_id) for floor_id in found_floors],
        )
    area_ids = found_areas or found.get(ItemType.AREA, set())
    location = SearchLocation(
        entity_ids=found.get(ItemType.ENTITY, set()),
        area_names=sorted(areas[area_id].name or area_id for area_id in area_ids),
        warnings=warnings,
        unavailable=[],
    )
    location.add_unavailable(set(unavailable))
    return location


def _entries(
    registry: Any, kind: str, query: str
) -> tuple[dict[str, Any], set[str], bool]:
    """The registry by id, the ids Core matches ``query`` with, and whether the
    registry answered: an empty one is told apart from a broken accessor."""
    try:
        if kind == "area":
            return (
                {area.id: area for area in registry.async_list_areas()},
                {area.id for area in find_areas(query, registry)},
                True,
            )
        return (
            {floor.floor_id: floor for floor in registry.async_list_floors()},
            {floor.floor_id for floor in find_floors(query, registry)},
            True,
        )
    except Exception:  # noqa: BLE001
        # This is a boundary around HA's evolving registry accessors. Preserve
        # the unavailable signal rather than converting an outage to no matches.
        return {}, set(), False
