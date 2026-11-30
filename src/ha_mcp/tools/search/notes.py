"""Warnings and partial marks ha_search adds for what the component did not search."""

from typing import Any

from ...errors import create_validation_error
from ..component_api import (
    ComponentCaps,
    component_supports,
    component_unusable_warning,
)
from ..helpers import raise_tool_error
from ..smart_search.graph import is_entity_id_shaped
from .component import _component_body_search_types
from .response import _merge_partial_reason, _ResolvedSearch


def _check_editor_body_support(
    req: _ResolvedSearch, caps: ComponentCaps | None
) -> list[str]:
    """Require an update before a body search can downgrade other requested surfaces."""
    if (
        not req.include_config
        or not req.body_eligible
        or component_supports(caps, "search_editor_bodies")
        or not {"automation", "script"}.intersection(_component_body_search_types(req))
    ):
        return []
    if caps is not None:
        raise_tool_error(
            create_validation_error(
                component_unusable_warning(
                    caps, "it cannot safely return automation or script definitions"
                ),
                parameter="include_config",
                suggestions=[
                    "Retry after updating, or omit include_config for metadata."
                ],
            )
        )
    return [
        component_unusable_warning(
            None, "automation and script definition searches may be incomplete"
        )
    ]


def _mark_unsearched(
    response: dict[str, Any], caps: ComponentCaps | None, advertised: bool, what: str
) -> None:
    """Mark the result partial because the component did not search ``what``."""
    reason = (
        f"The ha_mcp_tools component did not answer this search, so {what}."
        if advertised
        else component_unusable_warning(caps, what)
    )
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
            req.entry_references,
            "integration settings were not searched for entity references",
        )


def _describe_helper_search(
    response: dict[str, Any], req: _ResolvedSearch, caps: ComponentCaps | None
) -> None:
    """Point a helper search without the component at what it would add."""
    if caps is None and (
        req.body_eligible
        and (req.parsed_search_types is None or "helper" in req.parsed_search_types)
    ):
        response.setdefault("warnings", []).append(
            component_unusable_warning(
                caps, "only input_* helpers and helper config entries were searched"
            )
        )
