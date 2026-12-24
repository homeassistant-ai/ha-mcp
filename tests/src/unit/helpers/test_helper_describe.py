"""ha_config_list_helpers(describe=True): helper fields read from HA (#2632).

Every form, menu, stored item and help text below is Core's: the server's
client (``core_client``) talks to a real ``hass``. A flow helper's describe is
the step Core's own flow tool returns for it; a storage helper's is the field
list the ``ha_mcp_tools`` component serializes from Core's schema.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient, HomeAssistantCommandError
from ha_mcp.read_only import read_only_request
from ha_mcp.tools.tools_config_helpers import HelperConfigTools

from .._command_faults import registry_lookup_failing
from .._component_core import ws_result
from .._flow_step_core import assert_is_cores_step, core_formatted_step
from .._helper_tool_core import create_item, set_up
from .._template_helper_core import create_template_sensor, state_template
from .._tool_errors import rejected_call_body


def _fields(fields: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in fields}


@pytest.fixture
def tools(core_client: HomeAssistantClient) -> HelperConfigTools:
    """The tools on an install without the component."""
    return HelperConfigTools(core_client)


@pytest.fixture
async def flow_tools(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> HelperConfigTools:
    """The tools with the component, on a ``hass`` that serves Core's flow
    tools (``config`` and ``llm``)."""
    for domain in ("config", "llm"):
        assert await async_setup_component(hass, domain, {})
    return HelperConfigTools(component_core_client)


async def _describe(tools: HelperConfigTools, **kwargs: Any) -> dict[str, Any]:
    return await tools.ha_config_list_helpers(describe=True, **kwargs)


# --- storage helpers ---------------------------------------------------------


async def test_storage_helper_fields_are_cores_serialized_schema_unchanged(
    hass: HomeAssistant, flow_tools: HelperConfigTools, component_ws: Any
) -> None:
    """The field list is Core's create schema as the component serializes
    it, not reshaped; a field whose validator Core cannot serialize is named
    as untyped, not typed by hand."""
    await set_up(hass, "schedule")

    result = await _describe(flow_tools, helper_type="schedule")

    served = await ws_result(component_ws, "ha_mcp_tools/helper_schemas")
    assert result["source"] == "core_schema"
    assert result["fields"] == served["types"]["schedule"]["create"]
    assert "monday" in result["untyped_fields"]


async def test_paging_beside_describe_is_named_as_ignored(
    hass: HomeAssistant, flow_tools: HelperConfigTools
) -> None:
    """describe returns one form: a page size the call sets, the default's
    included, or an offset past the first item is named; none is not."""
    await set_up(hass, "schedule")

    paged = await _describe(flow_tools, helper_type="schedule", limit=10, offset=5)
    sized = await _describe(flow_tools, helper_type="schedule", limit=100)
    unpaged = await _describe(flow_tools, helper_type="schedule", offset=0)

    assert paged["warnings"] == [
        "limit, offset ignored: describe returns one form, not a list"
    ]
    assert sized["warnings"] == ["limit ignored: describe returns one form, not a list"]
    assert "warnings" not in unpaged


async def test_storage_helper_without_component_gets_no_made_up_field_list(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    """Core has no command that lists a storage helper's fields: without the
    component the answer says so instead of offering a list that can go stale."""
    await set_up(hass, "input_number")

    result = await _describe(tools, helper_type="input_number")

    assert result["source"] == "unavailable"
    assert "fields" not in result
    assert "ha_mcp_tools component" in result["note"]


async def _pool(hass: HomeAssistant, client: HomeAssistantClient) -> str:
    await set_up(hass, "input_number")
    return await create_item(client, "input_number", {"min": 0, "max": 40})


async def test_existing_storage_helper_reports_its_stored_item(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    flow_tools: HelperConfigTools,
) -> None:
    """Editing an existing helper starts from its stored values, returned
    beside Core's field list as Core stores them."""
    item_id = await _pool(hass, component_core_client)

    result = await _describe(flow_tools, helper_type="input_number", helper_id=item_id)

    assert result["stored"]["max"] == 40
    assert result["source"] == "core_schema"


@pytest.mark.parametrize("read", ["input_number/list", "config/entity_registry/get"])
async def test_a_read_core_refuses_is_not_a_missing_helper(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    tools: HelperConfigTools,
    entity_registry: er.EntityRegistry,
    read: str,
) -> None:
    item_id = await _pool(hass, core_client)
    entity_id = entity_registry.async_get_entity_id(
        "input_number", "input_number", item_id
    )

    with registry_lookup_failing(hass, read):
        with pytest.raises(HomeAssistantCommandError) as refused:
            await core_client.run_ws_command(
                {"type": read}
                if read == "input_number/list"
                else {"type": read, "entity_id": entity_id}
            )
        body = await rejected_call_body(
            _describe(tools, helper_type="input_number", helper_id=entity_id)
        )

    assert body["error"]["code"] != "RESOURCE_NOT_FOUND"
    assert body["ha_error_code"] == refused.value.code


async def test_existing_storage_helper_reports_current_values_without_component(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: HelperConfigTools
) -> None:
    item_id = await _pool(hass, core_client)

    result = await _describe(tools, helper_type="input_number", helper_id=item_id)

    assert result["stored"]["max"] == 40


async def test_helper_named_by_entity_id_reports_current_values_without_component(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    entity_registry: er.EntityRegistry,
    tools: HelperConfigTools,
) -> None:
    """The entity_id ha_config_set_helper returns finds the stored item too,
    also after the entity was renamed away from the storage id."""
    item_id = await _pool(hass, core_client)
    entity_id = entity_registry.async_get_entity_id(
        "input_number", "input_number", item_id
    )
    assert entity_id is not None
    entity_registry.async_update_entity(
        entity_id, new_entity_id="input_number.pool_temperature"
    )

    result = await _describe(
        tools, helper_type="input_number", helper_id="input_number.pool_temperature"
    )

    assert result["stored"]["max"] == 40


async def test_existing_person_reports_current_values_without_component(
    hass: HomeAssistant, core_client: HomeAssistantClient, tools: HelperConfigTools
) -> None:
    """person/list nests the editable persons under "storage"."""
    await set_up(hass, "person")
    item_id = await create_item(
        core_client, "person", {"device_trackers": ["device_tracker.pat_phone"]}
    )

    result = await _describe(tools, helper_type="person", helper_id=item_id)

    assert result["stored"]["device_trackers"] == ["device_tracker.pat_phone"]


async def test_unknown_storage_helper_is_an_error_not_a_field_list(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    await set_up(hass, "input_number")

    with pytest.raises(ToolError, match="RESOURCE_NOT_FOUND"):
        await _describe(tools, helper_type="input_number", helper_id="gone")


async def test_read_only_still_describes_a_storage_helper_type(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    await set_up(hass, "input_number")

    with read_only_request():
        result = await _describe(tools, helper_type="input_number")

    assert result["source"] == "unavailable"


async def test_describe_only_parameters_are_refused_without_describe(
    tools: HelperConfigTools,
) -> None:
    with pytest.raises(ToolError, match="apply only with describe=True"):
        await tools.ha_config_list_helpers(helper_type="counter", helper_id="c1")


async def test_a_menu_choice_for_a_storage_helper_is_refused_not_ignored(
    hass: HomeAssistant, tools: HelperConfigTools
) -> None:
    await set_up(hass, "counter")

    with pytest.raises(ToolError) as exc_info:
        await _describe(tools, helper_type="counter", menu_choice="sensor")

    error = json.loads(str(exc_info.value))["error"]
    assert "menu_choice 'sensor' does not apply" in error["message"]
    assert error["suggestion"] == "Drop menu_choice"


# --- flow helpers -------------------------------------------------------------


async def test_a_flow_helper_is_described_by_cores_step_unchanged(
    hass: HomeAssistant, flow_tools: HelperConfigTools
) -> None:
    """The derivative form is what Core's own flow formatter makes of it,
    every selector setting and text included, and the flow opened to read it
    is closed again."""
    result = await _describe(flow_tools, helper_type="derivative")

    raw = await hass.config_entries.flow.async_init(
        "derivative", context={"source": "user"}
    )
    expected = await core_formatted_step(hass, raw, "derivative")
    hass.config_entries.flow.async_abort(raw["flow_id"])
    assert_is_cores_step(result["step"], expected, same_flow=False)
    assert result["source"] == "config_flow"
    assert hass.config_entries.flow.async_progress() == []


async def test_a_menu_helper_shows_its_menu_until_a_branch_is_chosen(
    hass: HomeAssistant, flow_tools: HelperConfigTools
) -> None:
    """A menu-rooted helper names its sub-types; menu_choice describes the
    form behind one, Core's section included as Core sends it."""
    menu = await _describe(flow_tools, helper_type="template")
    sensor = await _describe(flow_tools, helper_type="template", menu_choice="sensor")

    assert menu["step"]["type"] == "menu"
    assert {"sensor", "binary_sensor"} <= set(menu["step"]["menu_options"])
    assert sensor["step"]["step_id"] == "sensor"
    section = _fields(sensor["step"]["fields"])["additional_options"]
    assert section["type"] == "expandable"
    assert "availability" in _fields(section["schema"])
    assert hass.config_entries.flow.async_progress() == []


@pytest.mark.parametrize("existing", [False, True], ids=["setup", "existing"])
async def test_read_only_still_describes_a_flow_based_helper(
    hass: HomeAssistant, flow_tools: HelperConfigTools, existing: bool
) -> None:
    helper_id = (await create_template_sensor(hass, "1")).entry_id if existing else None

    with read_only_request():
        result = await _describe(
            flow_tools,
            helper_type="template",
            menu_choice=None if existing else "sensor",
            helper_id=helper_id,
        )

    assert "state" in _fields(result["step"]["fields"])
    assert result["source"] == ("options_flow" if existing else "config_flow")


async def test_entry_of_another_helper_type_is_refused_without_opening_its_flow(
    hass: HomeAssistant, flow_tools: HelperConfigTools
) -> None:
    """Describing a template's entry as a utility meter must not show its options."""
    entry = await create_template_sensor(hass, "1")
    started = AsyncMock(wraps=hass.config_entries.options.async_init)

    with (
        patch.object(hass.config_entries.options, "async_init", started),
        pytest.raises(ToolError, match="belongs to domain 'template'"),
    ):
        await _describe(
            flow_tools, helper_type="utility_meter", helper_id=entry.entry_id
        )

    started.assert_not_awaited()


async def test_existing_flow_helper_shows_its_current_values_and_closes_the_flow(
    hass: HomeAssistant, flow_tools: HelperConfigTools
) -> None:
    """The options form's fields carry the stored values as Core suggests
    them, and the options flow opened to read them is never left open."""
    entry = await create_template_sensor(hass, "1 + 1")

    result = await _describe(
        flow_tools, helper_type="template", helper_id=entry.entry_id
    )

    state = _fields(result["step"]["fields"])["state"]
    assert state["suggested_value"] == state_template("1 + 1")
    assert result["source"] == "options_flow"
    assert hass.config_entries.options.async_progress() == []
