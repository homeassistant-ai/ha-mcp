"""Warnings and partial marks ha_search adds for what the component did not search."""

from typing import Any

from ..component_advice import component_unusable_warning
from ..component_api import ComponentCaps
from ..no_component import no_component_only
from ..smart_search.graph import is_entity_id_shaped
from .component import _component_body_search_types
from .entities import _composed_name_notes
from .response import _merge_partial_reason, _ResolvedSearch


@no_component_only
def _check_editor_body_support(
    req: _ResolvedSearch, caps: ComponentCaps | None
) -> list[str]:
    """Say a body search the component did not serve may be incomplete."""
    if (
        not req.include_config
        or not req.body_eligible
        or not {"automation", "script"}.intersection(_component_body_search_types(req))
    ):
        return []
    return [
        component_unusable_warning(
            caps, "automation and script definition searches may be incomplete"
        )
    ]


def _mark_unsearched(
    response: dict[str, Any], caps: ComponentCaps | None, what: str
) -> None:
    """Mark the result partial because the component did not search ``what``.

    A component that fails the search counts as missing.
    """
    reason = component_unusable_warning(caps, what)
    response.setdefault("warnings", []).append(reason)
    response["partial"] = True
    _merge_partial_reason(response, reason)


def _describe_entry_search(
    response: dict[str, Any],
    req: _ResolvedSearch,
    caps: ComponentCaps | None,
    component_answered: bool,
) -> None:
    """Mark an entity-ID search partial when integration settings went unsearched."""
    if not req.body_eligible or (
        req.parsed_search_types is not None
        and "config_entry" not in req.parsed_search_types
    ):
        return
    if component_answered and req.entry_references:
        return
    if (
        is_entity_id_shaped(req.query_text.lower())
        or req.parsed_search_types is not None
    ):
        _mark_unsearched(
            response,
            caps,
            "integration settings were not searched for entity references",
        )


def _describe_helper_search(
    response: dict[str, Any],
    req: _ResolvedSearch,
    caps: ComponentCaps | None,
    component_answered: bool,
) -> None:
    """Point a helper search the component did not serve at what it would add."""
    if not component_answered and (
        req.body_eligible
        and (req.parsed_search_types is None or "helper" in req.parsed_search_types)
    ):
        response.setdefault("warnings", []).append(
            component_unusable_warning(
                caps, "only input_* helpers and helper config entries were searched"
            )
        )


def _add_search_notes(
    response: dict[str, Any],
    req: _ResolvedSearch,
    caps: ComponentCaps | None,
    *,
    component_answered: bool,
    name_requested: bool,
    disabled_requested: bool,
) -> None:
    """Say in the finished answer what was not searched, and why."""
    notes = _composed_name_notes(
        name_served=component_answered,
        caps=caps,
        name_requested=name_requested,
        nothing_found=bool(req.query_text)
        and not response.get("count")
        and not response.get("entity_total_matches")
        and not response.get("config_total_matches"),
    )
    if not component_answered:
        notes = _check_editor_body_support(req, caps) + notes
    response.setdefault("warnings", []).extend(notes)
    _describe_entry_search(response, req, caps, component_answered)
    _describe_helper_search(response, req, caps, component_answered)
    if (
        req.registry_eligible
        and disabled_requested
        and not (component_answered and req.include_disabled)
    ):
        _mark_unsearched(response, caps, "disabled registry entries were not searched")
