"""Search degradation with and without the component's shared surface."""

import logging
import uuid

import pytest

from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT

from ..utilities.assertions import MCPAssertions
from ..utilities.cleanup import CleanupSteps
from ..utilities.scene_fragments import is_structural_scene_fragment, is_yaml_scene_gap
from ..utilities.topology import component_surface_available

logger = logging.getLogger(__name__)


_YAML_ITEM_GAP = "not scanned (per-id config endpoint returned 404"
# Without the component only input_* helpers' and helper entries' settings are
# searched; the search says so and points at the component.
_HELPER_HINT = "only input_* helpers and helper config entries were searched"
_SETTINGS_UNSEARCHED = "integration settings were not searched"


def _assert_only_yaml_scene_degradation(data: dict) -> None:
    """Every degradation the response reports is the YAML-scene one (#2292).

    ``partial_reason`` is one string joining its fragments with `` ; ``, so it
    is split back apart — a response whose reason mixes the structural
    YAML-scene fragment with a "per-id fetch raised" one must fail, not pass on
    the strength of the acceptable half. The classification itself lives in
    ``utilities/scene_fragments.py``, pinned by
    ``tests/src/unit/automation/test_scene_fragment_matcher.py``.
    """
    fragments = list(data.get("warnings") or [])
    fragments += [
        part.strip()
        for part in (data.get("partial_reason") or "").split(" ; ")
        if part.strip()
    ]
    # The seeded package automation and script (custom_packages/
    # e2e_yaml_defined.yaml) are the same structural gap for their domains: the
    # legacy path reads bodies from Core's config API, which answers 404 for them.
    yaml_item_gaps = [text for text in fragments if _YAML_ITEM_GAP in text]
    if data.get("partial") is True:
        # Only a YAML gap explains an omission; the attribute-only note
        # describes scenes that were still scored.
        assert yaml_item_gaps or any(is_yaml_scene_gap(text) for text in fragments), (
            f"A partial result must name a YAML gap: {data}"
        )
    offenders = [
        text
        for text in fragments
        if text not in yaml_item_gaps
        and not is_structural_scene_fragment(text)
        and _HELPER_HINT not in text
    ]
    assert not offenders, (
        "Only the structural YAML fragments are acceptable without a "
        f"component surface; got {offenders}"
    )


@pytest.mark.component_topology
@pytest.mark.asyncio
async def test_search_entities_successful_fuzzy_search_no_warning(mcp_client):
    """Test that successful fuzzy search returns no warning or partial flag.

    Issue #214: Normal fuzzy search should work without fallback indicators.
    """
    logger.info("Testing successful fuzzy search has no fallback indicators")

    async with MCPAssertions(mcp_client) as mcp:
        data = await mcp.call_tool_success(
            "ha_search",
            {"query": "light", "limit": 5, "exact_match": False},
        )

    assert data.get("success") is True
    if component_surface_available():
        assert data.get("search_type") == "name_search"
        # A search the component serves has no warning or partial flag
        assert not data.get("warnings"), f"Unexpected warnings: {data.get('warnings')}"
        assert "partial" not in data or data.get("partial") is not True
    else:
        assert data.get("search_type") == "fuzzy_search"
        # #2292: with no active component entry the search runs on the legacy
        # REST path, whose /config/scene/config endpoint serves only storage
        # scenes — a YAML-defined scene carrying an ``id:`` is indistinguishable
        # in the registry and then 404s. That gap is structural, not a fetch
        # outage, and ``smart_search/_scenes.py`` classifies the 404 as
        # ``yaml_skipped`` so the wording says so. This branch pins that wording
        # as the ONLY degradation this topology may produce: a fetch failure or
        # any other non-404 cause still has to fail the test.
        _assert_only_yaml_scene_degradation(data)
    # Strong matches should not include suggestions
    assert "suggestions" not in data, "Strong matches should not include suggestions"

    logger.info("Fuzzy search succeeded without fallback indicators")


@pytest.mark.component_topology
@pytest.mark.asyncio
async def test_an_entity_id_search_covers_integration_settings_or_says_it_did_not(
    mcp_client,
):
    """With the component, integration settings are searched for the entity ID;
    without it, the result is partial and says to install the component."""
    async with MCPAssertions(mcp_client) as mcp:
        data = await mcp.call_tool_success("ha_search", {"query": "zone.home"})

    unsearched = [w for w in data.get("warnings") or [] if _SETTINGS_UNSEARCHED in w]
    if component_surface_available():
        assert "config_entry" in data["search_types"], data
        assert not unsearched, data
    else:
        assert data["partial"] is True, data
        assert unsearched and COMPONENT_INSTALL_HINT in unsearched[0], data
        assert any(_HELPER_HINT in w for w in data["warnings"]), data


@pytest.mark.component_topology
@pytest.mark.asyncio
async def test_registry_searches_answer_with_the_component_and_are_refused_without(
    mcp_client,
):
    """#3354: the reason an entity is disabled, the entities page's filters, a
    registry field and Home Assistant's own name search, on a disabled helper."""
    name = f"e2e registry probe {uuid.uuid4().hex[:8]}"
    async with MCPAssertions(mcp_client) as mcp:
        created = await mcp.call_tool_success(
            "ha_config_set_helper", {"helper_type": "input_boolean", "name": name}
        )
        entity_id = created["entity_id"]
        try:
            await mcp.call_tool_success(
                "ha_set_entity", {"entity_id": entity_id, "enabled": False}
            )

            searches = [
                {"disabled_by": "user"},
                {"query": name, "disabled_by": "user"},
                {"status_filter": "disabled", "integration_filter": "input_boolean"},
                {
                    "query": name,
                    "include_disabled": True,
                    "result_fields": ["entity_id", "platform", "disabled_by"],
                },
                {"query": name, "registry_type": "entity", "include_disabled": True},
            ]
            if not component_surface_available():
                for search in searches:
                    await mcp.call_tool_failure(
                        "ha_search", search, "ha_mcp_tools component"
                    )
                return

            *listings, by_field, names = [
                await mcp.call_tool_success("ha_search", {**search, "limit": 200})
                if "registry_type" not in search
                else await mcp.call_tool_success("ha_search", search)
                for search in searches
            ]

            for unknown in (
                {"disabled_by": "nobody"},
                {"status_filter": "asleep"},
                {"query": name, "registry_type": "nothing"},
                {"query": "zone.home", "result_fields": ["entity_id", "no_such_field"]},
            ):
                refused = await mcp.call_tool_failure("ha_search", unknown)
                assert refused["error"]["code"].startswith("VALIDATION_"), refused
        finally:
            with CleanupSteps() as cleanup, cleanup.step():
                await mcp.call_tool_success(
                    "ha_remove_helpers_integrations",
                    {
                        "target": entity_id,
                        "helper_type": "input_boolean",
                        "confirm": True,
                    },
                )

    for listing in listings:
        assert entity_id in {hit["entity_id"] for hit in listing["entities"]}, listing
    assert by_field["entities"] == [
        {"entity_id": entity_id, "platform": "input_boolean", "disabled_by": "user"}
    ]
    assert entity_id in str(names["registry_matches"]), names
