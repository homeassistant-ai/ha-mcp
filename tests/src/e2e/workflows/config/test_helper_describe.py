"""
E2E tests for ha_config_list_helpers(describe=True) (#2632, #3304).

A flow helper is described by the step Home Assistant's flow opens with:
with the component, Core's own flow tool's step (fields with HA's labels and
help text); without it, Core's REST step as served. A storage helper's fields
are Core's schema via the component, and an existing one's stored item is
returned as Core stores it.
"""

import logging

import pytest

from ...utilities.assertions import (
    MCPAssertions,
    assert_mcp_success,
    safe_call_tool,
)
from ...utilities.topology import component_surface_available

logger = logging.getLogger(__name__)


async def _describe(mcp_client, **args) -> dict:
    result = await mcp_client.call_tool(
        "ha_config_list_helpers", {"describe": True, **args}
    )
    return assert_mcp_success(result, f"describe {args}")


def _step_fields(step: dict) -> dict[str, dict]:
    """A step's fields by name: Core's flow tool's ``fields`` with the
    component, Core's REST ``data_schema`` without it."""
    return {f["name"]: f for f in step.get("fields", step.get("data_schema") or [])}


def _suggested(field: dict):
    """The value a form shows, lifted by Core's flow tool or, from REST, in
    the field's ``description``."""
    if "suggested_value" in field:
        return field["suggested_value"]
    description = field.get("description")
    return description.get("suggested_value") if isinstance(description, dict) else None


@pytest.mark.asyncio
@pytest.mark.config
@pytest.mark.component_topology
async def test_flow_helper_fields_carry_ha_own_help_text(mcp_client):
    """An agent learns what a template sensor's state field means from HA
    itself; without the component the step says what it lacks."""
    data = await _describe(mcp_client, helper_type="template", menu_choice="sensor")

    state = _step_fields(data["step"])["state"]
    assert state["required"] is True
    if component_surface_available():
        assert state.get("description"), state
        assert state.get("label"), state
    else:
        assert any("ha_mcp_tools" in w for w in data["warnings"]), data


@pytest.mark.asyncio
@pytest.mark.config
@pytest.mark.component_topology
async def test_the_catalogs_list_what_home_assistant_can_create(mcp_client):
    """The helper types with the categories Core gives them, and Core's own
    search for an integration, which the component runs."""
    helpers = assert_mcp_success(
        await mcp_client.call_tool(
            "ha_config_list_helpers",
            {"helper_type": "all", "catalog": True, "category": "helpers"},
        ),
        "helper catalog",
    )
    search = {"catalog": True, "query": "met"}
    async with MCPAssertions(mcp_client) as mcp:
        if component_surface_available():
            integrations = await mcp.call_tool_success("ha_get_integration", search)
            assert integrations["result"], integrations
        else:
            await mcp.call_tool_failure(
                "ha_get_integration", search, expected_error="ha_mcp_tools"
            )

    # The unit tests cover the rows; this checks the tools answer over MCP.
    rows = {row["helper_type"]: row for row in helpers["catalog"]}
    assert "helpers.calculate_value" in rows["derivative"]["categories"], rows


@pytest.mark.asyncio
@pytest.mark.config
async def test_menu_helper_without_choice_lists_its_sub_types(mcp_client):
    data = await _describe(mcp_client, helper_type="template")

    assert data["step"]["type"] == "menu", data
    assert "sensor" in data["step"]["menu_options"]


@pytest.mark.asyncio
@pytest.mark.config
async def test_existing_flow_helper_reports_only_editable_fields_with_values(
    mcp_client,
):
    """Describing a created utility meter shows what its options flow allows."""
    created = assert_mcp_success(
        await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "utility_meter",
                "name": "E2E Describe Meter",
                "config": {"source": "sensor.outlet_1_power", "cycle": "daily"},
            },
        ),
        "create utility_meter",
    )
    entry_id = created["data"]["entry_id"]
    try:
        data = await _describe(
            mcp_client, helper_type="utility_meter", helper_id=entry_id
        )
        fields = _step_fields(data["step"])
        assert _suggested(fields["source"]) == "sensor.outlet_1_power"
        # HA does not offer the reset cycle for editing after creation.
        assert "cycle" not in fields
    finally:
        await safe_call_tool(
            mcp_client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )


@pytest.mark.asyncio
@pytest.mark.config
async def test_existing_storage_helper_reports_current_values(
    mcp_client, cleanup_tracker
):
    """Core's stored item is returned as it is, beside Core's field list when
    the component serves it."""
    created = assert_mcp_success(
        await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_number",
                "name": "E2E Describe Number",
                "config": {"min": 0, "max": 40},
            },
        ),
        "create input_number",
    )
    entity_id = created["entity_id"]
    cleanup_tracker.track("input_number", entity_id)
    helper_id = created["data"]["id"]

    data = await _describe(mcp_client, helper_type="input_number", helper_id=helper_id)

    assert data["stored"]["max"] == 40, data


@pytest.mark.asyncio
@pytest.mark.config
@pytest.mark.component_topology
async def test_a_multi_form_helper_shows_what_follows_its_first_form(mcp_client):
    """Core's step says a form follows; with the component the later form is
    read from Core's own declaration of the flow."""
    data = await _describe(mcp_client, helper_type="generic_thermostat")

    assert data["step"]["last_step"] is False, data
    if component_surface_available():
        (presets,) = data["later_forms"]
        assert presets["step_id"] == "presets", data
    else:
        assert "later_forms" not in data, data


@pytest.mark.asyncio
@pytest.mark.config
async def test_a_storage_field_set_to_null_is_removed(mcp_client, cleanup_tracker):
    """Core's update writes the whole item, so null drops the field from it
    and the fields the update leaves out stay."""
    created = assert_mcp_success(
        await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_number",
                "name": "E2E Null Number",
                "config": {"min": 0, "max": 40, "initial": 10},
            },
        ),
        "create input_number",
    )
    cleanup_tracker.track("input_number", created["entity_id"])
    helper_id = created["data"]["id"]

    assert_mcp_success(
        await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_number",
                "helper_id": helper_id,
                "config": {"initial": None},
            },
        ),
        "clear initial",
    )

    data = await _describe(mcp_client, helper_type="input_number", helper_id=helper_id)
    stored = data["stored"]
    assert stored.get("initial") is None, data
    assert stored["max"] == 40, data
