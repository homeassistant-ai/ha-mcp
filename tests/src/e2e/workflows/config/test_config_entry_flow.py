"""
E2E tests for Config Entry Flow API.

Covers:
- Creating a form-only helper (min_max, mold_indicator)
- Creating a multi-form helper one form per call (history_stats — user,
  state, options; compensation — an object selector with fields, #3304)
- Creating a menu-based helper (group — menu then form)
- A menu answered with config: Core's refusal, the flow kept at its menu
- Deletion of config-entry-based helpers
"""

import logging

import pytest

from ...utilities.assertions import MCPAssertions, safe_call_tool
from ...utilities.topology import component_surface_available
from ...utilities.wait_helpers import wait_for_tool_result

logger = logging.getLogger(__name__)


async def _create_config_entry_helper(
    mcp_client,
    helper_type: str,
    config: dict,
    description: str,
    menu_choice: str | None = None,
) -> str:
    """Create a config entry helper via unified ha_config_set_helper.

    ``menu_choice`` answers the flow's opening menu and ``config`` the form
    behind it. Polls until the new entry is registered, returns entry_id.
    """
    async with MCPAssertions(mcp_client) as mcp:
        data = await mcp.call_tool_success(
            "ha_config_set_helper",
            {
                "helper_type": helper_type,
                "menu_choice": menu_choice,
                "config": config,
            },
        )
    assert data.get("success") is True
    entry_id = data.get("entry_id")
    assert entry_id is not None
    logger.info(f"Created {description}: {entry_id}")

    await wait_for_tool_result(
        mcp_client,
        tool_name="ha_get_integration",
        arguments={"entry_id": entry_id},
        predicate=lambda d: d.get("success") is True,
        description=f"{description} is registered",
    )
    return entry_id


def _field(fields: list[dict], name: str) -> dict:
    """The field ``name`` of a step's field list."""
    return next(field for field in fields if field["name"] == name)


@pytest.mark.asyncio
@pytest.mark.config
@pytest.mark.slow
class TestConfigEntryFlow:
    """Test Config Entry Flow helper creation."""

    async def test_create_min_max_helper(self, mcp_client):
        """Create a min_max helper (single form step, no menu)."""
        config = {
            "name": "test_min_max_e2e",
            "entity_ids": [
                "sensor.demo_temperature",
                "sensor.demo_outside_temperature",
            ],
            "type": "min",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "min_max", config, "min_max helper"
        )

        await safe_call_tool(
            mcp_client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )

    async def test_create_history_stats_helper(self, mcp_client):
        """Create a history_stats helper (issue #2187).

        Three forms — user, state, options — each answered in its own call
        with the flow_id the previous answer returned, as the HA dialog walks
        them. The options form takes exactly two of start/end/duration.
        """
        async with MCPAssertions(mcp_client) as mcp:
            state_form = await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "history_stats",
                    "config": {
                        "name": "test_history_stats_e2e",
                        "entity_id": "sensor.demo_temperature",
                        "type": "time",
                    },
                },
            )
            flow_id = state_form["flow_id"]
            try:
                assert state_form["step"]["step_id"] == "state", state_form
                options_form = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        "helper_type": "history_stats",
                        "flow_id": flow_id,
                        "config": {"state": ["22.5"]},
                    },
                )
                assert options_form["step"]["step_id"] == "options", options_form
                data = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        "helper_type": "history_stats",
                        "flow_id": flow_id,
                        "config": {
                            "start": "{{ today_at('00:00') }}",
                            "end": "{{ now() }}",
                        },
                    },
                )
            except BaseException:
                await safe_call_tool(
                    mcp_client,
                    "ha_config_set_helper",
                    {"helper_type": "history_stats", "flow_id": flow_id, "abort": True},
                )
                raise
        assert data.get("success") is True
        entry_id = data.get("entry_id")
        assert entry_id is not None

        try:
            entity_ids = data.get("entity_ids") or []
            assert entity_ids, f"No entity_ids in response: {data}"
            await wait_for_tool_result(
                mcp_client,
                tool_name="ha_get_state",
                arguments={"entity_id": entity_ids[0]},
                predicate=lambda d: d.get("data", {}).get("entity_id") == entity_ids[0],
                description="history_stats helper entity is queryable",
            )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    @pytest.mark.component_topology
    async def test_create_compensation_helper(self, mcp_client):
        """Create a compensation helper form by form (issue #3304).

        Its second form holds an object selector with ``fields`` inside a
        section, which the tools crashed on. The step comes back as Core
        gives it: formatted ``fields`` through the component, Core's raw
        ``data_schema`` without it.
        """
        points = [
            {"uncompensated_value": 0.0, "compensated_value": 1.0},
            {"uncompensated_value": 10.0, "compensated_value": 11.0},
        ]
        component = component_surface_available()
        form_key = "fields" if component else "data_schema"
        async with MCPAssertions(mcp_client) as mcp:
            opened = await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "compensation",
                    "config": {
                        "name": "test_compensation_e2e",
                        "entity_id": "sensor.demo_temperature",
                    },
                },
            )
            flow_id = opened["flow_id"]
            try:
                step = opened["step"]
                assert step["step_id"] == "options", opened
                polynomial = _field(step[form_key], "polynomial_config")
                data_points = _field(polynomial["schema"], "data_points")
                assert set(data_points["selector"]["object"]["fields"]) == {
                    "uncompensated_value",
                    "compensated_value",
                }, data_points
                data = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        "helper_type": "compensation",
                        "flow_id": flow_id,
                        "config": {
                            "polynomial_config": {"data_points": points, "degree": 1}
                        },
                    },
                )
            except BaseException:
                await safe_call_tool(
                    mcp_client,
                    "ha_config_set_helper",
                    {"helper_type": "compensation", "flow_id": flow_id, "abort": True},
                )
                raise
        entry_id = data.get("entry_id")
        assert entry_id is not None, data

        try:
            async with MCPAssertions(mcp_client) as mcp:
                if component:
                    read = await mcp.call_tool_success(
                        "ha_get_integration",
                        {"entry_id": entry_id, "include_options": True},
                    )
                    stored = read["entry"]["options"]["polynomial_config"]
                    assert stored["data_points"] == points, read
                else:
                    read = await mcp.call_tool_success(
                        "ha_get_integration",
                        {"entry_id": entry_id, "include_flow": "options"},
                    )
                    shown = _field(
                        _field(
                            read["flow_preview"]["data_schema"], "polynomial_config"
                        )["schema"],
                        "data_points",
                    )
                    assert shown["description"]["suggested_value"] == points, read
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_create_mold_indicator_helper(self, mcp_client):
        """Create a mold_indicator helper (issue #2187).

        Single form step taking three source entities plus a calibration
        factor, which HA rejects at zero.
        """
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "mold_indicator",
                    "config": {
                        "name": "test_mold_indicator_e2e",
                        "indoor_temp_sensor": "sensor.demo_temperature",
                        "indoor_humidity_sensor": "sensor.demo_humidity",
                        "outdoor_temp_sensor": "sensor.demo_outside_temperature",
                        "calibration_factor": 2.0,
                    },
                },
            )
        assert data.get("success") is True
        entry_id = data.get("entry_id")
        assert entry_id is not None

        try:
            entity_ids = data.get("entity_ids") or []
            assert entity_ids, f"No entity_ids in response: {data}"
            await wait_for_tool_result(
                mcp_client,
                tool_name="ha_get_state",
                arguments={"entity_id": entity_ids[0]},
                predicate=lambda d: d.get("data", {}).get("entity_id") == entity_ids[0],
                description="mold_indicator helper entity is queryable",
            )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_create_group_helper_light(self, mcp_client):
        """Create a light group helper (menu then form flow)."""
        config = {
            "name": "test_light_group_e2e",
            "entities": [],  # empty list is valid
            "hide_members": False,
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "group", config, "light group helper", "light"
        )

        await safe_call_tool(
            mcp_client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )

    async def test_create_template_sensor(self, mcp_client):
        """Create a template sensor helper end-to-end."""
        config = {
            "name": "test_template_sensor_e2e",
            "state": "{{ states('sun.sun') }}",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "template", config, "template sensor", "sensor"
        )

        await safe_call_tool(
            mcp_client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )

    @pytest.mark.component_topology
    async def test_update_template_sensor_availability(self, mcp_client):
        """Persist and read a template field nested under additional options."""
        config = {
            "name": "test_template_availability_e2e",
            "state": "{{ 1 }}",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client,
            "template",
            config,
            "template sensor with availability",
            "sensor",
        )
        availability = "{{ has_value('sensor.demo_temperature') }}"
        update = {
            "helper_type": "template",
            "helper_id": entry_id,
            "action": "update",
        }

        try:
            async with MCPAssertions(mcp_client) as mcp:
                # A key the section does not declare is refused by Home
                # Assistant itself, and the flow stays open to be answered.
                refused = await mcp.call_tool_failure(
                    "ha_config_set_helper",
                    {
                        **update,
                        "config": {
                            "additional_options": {"availabilty": "{{ false }}"}
                        },
                    },
                )
                assert "availabilty" in str(refused), refused
                update_data = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        **update,
                        "flow_id": refused["flow_id"],
                        "config": {
                            "additional_options": {"availability": availability}
                        },
                    },
                )
            warnings = update_data.get("warnings") or []
            # Without the component the options cannot be read for the
            # pre-write backup, and the response says so (#2632).
            skipped = [w for w in warnings if w.startswith("No pre-write backup")]
            if component_surface_available():
                assert skipped == []
            else:
                assert len(skipped) == 1 and "unknown_command" in skipped[0]

            async with MCPAssertions(mcp_client) as mcp:
                integration_data = await mcp.call_tool_success(
                    "ha_get_integration",
                    {"entry_id": entry_id, "include_flow": "options"},
                )
            options = (integration_data.get("entry") or {}).get("options") or {}
            # Stored options keep the section nested; the options-form read
            # (no custom component) lists its fields at the top level.
            section = options.get("additional_options", options)
            assert section.get("availability") == availability, (
                "Nested availability option was not persisted or read back; "
                f"got {options!r}"
            )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_create_template_binary_sensor(self, mcp_client):
        """Create a template binary sensor helper end-to-end."""
        config = {
            "name": "test_template_binary_sensor_e2e",
            "state": "{{ is_state('sun.sun', 'above_horizon') }}",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "template", config, "template binary sensor", "binary_sensor"
        )

        await safe_call_tool(
            mcp_client,
            "ha_remove_helpers_integrations",
            {"target": entry_id, "confirm": True},
        )

    async def test_create_template_sensor_with_icon(self, mcp_client):
        """A template (flow) helper accepts `icon` and HA applies it to the
        resulting entity via the entity-registry icon override.

        This is the end-to-end proof for flow-helper icon support: the unit
        test only checks the WS wire format against a mock; here a real
        template sensor is created with an icon and HA's own state for the
        entity must report that icon.
        """
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "template",
                    "menu_choice": "sensor",
                    "config": {
                        "name": "e2e icon template",
                        "state": "{{ states('sun.sun') }}",
                    },
                    "icon": "mdi:flash",
                    "wait": True,
                },
            )
        assert data.get("success") is True
        entry_id = data.get("entry_id")
        assert entry_id is not None

        try:
            # icon is echoed back in the flow response (applied registry override).
            assert data.get("icon") == "mdi:flash", f"icon not echoed: {data}"
            entity_ids = data.get("entity_ids") or []
            assert entity_ids, f"No entity_ids in response: {data}"
            entity_id = entity_ids[0]
            # HA surfaces the entity-registry icon override in the entity's
            # state attributes — poll until it propagates.
            await wait_for_tool_result(
                mcp_client,
                tool_name="ha_get_state",
                arguments={"entity_id": entity_id},
                predicate=lambda d: (
                    d.get("data", {}).get("attributes", {}).get("icon") == "mdi:flash"
                ),
                description="template sensor icon override applied by HA",
            )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_get_entity_config_entry_id_and_options_optimal_path(
        self, mcp_client
    ):
        """End-to-end of the issue #1457 optimal read sequence:

            ha_get_entity(entity_id)                  -> config_entry_id
            ha_get_integration(entry_id,
                               include_options=True)  -> template body

        ``ha_get_entity`` surfaces ``config_entry_id`` and the entry read
        surfaces a UI template helper's body. Without the custom component
        that read opens no options flow (#2987): it warns, and
        ``include_flow="options"`` reads the body from the options form.
        """
        body_marker = "optimalpathtemplatebody8829"
        name = "e2e optimal path template"
        # HA derives a template helper's entity_id from its name (slugified),
        # e.g. "Weather Message" -> sensor.weather_message (issue #1457).
        entity_id = "sensor.e2e_optimal_path_template"
        config = {
            "name": name,
            "state": "{{ states('sensor." + body_marker + "') }}",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "template", config, "template sensor (optimal path)", "sensor"
        )
        try:
            # Change #2: ha_get_entity surfaces the parent config_entry_id, so
            # an agent can jump straight to ha_get_integration without scanning
            # a domain list. Poll because the template entity registers shortly
            # after its config entry; the predicate also asserts the field.
            ge_data = await wait_for_tool_result(
                mcp_client,
                tool_name="ha_get_entity",
                arguments={"entity_id": entity_id},
                predicate=lambda d: (
                    (d.get("entity_entry") or {}).get("config_entry_id") == entry_id
                ),
                timeout=60,
                description="ha_get_entity surfaces config_entry_id",
            )
            assert ge_data["entity_entry"]["config_entry_id"] == entry_id, (
                "ha_get_entity must surface the parent config_entry_id"
            )

            async with MCPAssertions(mcp_client) as mcp:
                gi_data = await mcp.call_tool_success(
                    "ha_get_integration",
                    {"entry_id": entry_id, "include_options": True},
                )
                if "options" not in gi_data["entry"]:
                    assert "ha_mcp_tools" in gi_data["warnings"][0], gi_data
                    gi_data = await mcp.call_tool_success(
                        "ha_get_integration",
                        {"entry_id": entry_id, "include_flow": "options"},
                    )
            assert body_marker in str(gi_data["entry"]["options"]), (
                "the entry read should surface the template body for a "
                "UI-created template helper"
            )
            logger.info("✅ optimal read sequence verified end-to-end")
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_include_options_reports_stored_hide_members(self, mcp_client):
        """Regression for issue #1575: report stored options, not schema defaults.

        A group helper created with ``hide_members=True`` exposes BOTH
        ``default: False`` and ``description.suggested_value: True`` on the
        same options-flow field; the entry read must report the stored
        ``True``, not the static default the buggy precedence used to pick.
        """
        config = {
            "name": "test_hide_members_1575_e2e",
            "entities": [],  # empty keeps the test self-contained; the
            # hide_members OPTION is stored regardless of membership
            "hide_members": True,
        }
        entry_id = await _create_config_entry_helper(
            mcp_client,
            "group",
            config,
            "light group helper (hide_members=True)",
            "light",
        )
        try:
            async with MCPAssertions(mcp_client) as mcp:
                gi_data = await mcp.call_tool_success(
                    "ha_get_integration",
                    {"entry_id": entry_id, "include_flow": "options"},
                )
            options = (gi_data.get("entry") or {}).get("options") or {}
            assert options.get("hide_members") is True, (
                "the entry read must report the stored hide_members=True, "
                f"not the schema default False (issue #1575); got {options!r}"
            )
            logger.info("✅ stored hide_members=True surfaced by the entry read")
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_update_min_max_helper(self, mcp_client):
        """Update an existing min_max helper via options flow (upsert with entry_id)."""
        config = {
            "name": "test_min_max_update_e2e",
            "entity_ids": ["sensor.demo_temperature"],
            "type": "min",
        }
        entry_id = await _create_config_entry_helper(
            mcp_client, "min_max", config, "min_max helper for update test"
        )

        try:
            # Update via options flow
            updated_config = {
                "entity_ids": [
                    "sensor.demo_temperature",
                    "sensor.demo_outside_temperature",
                ],
                "type": "max",
            }
            async with MCPAssertions(mcp_client) as mcp:
                update_data = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {
                        "helper_type": "min_max",
                        "name": "test_min_max_update_e2e",
                        "config": updated_config,
                        # unified tool normalizes entry_id -> helper_id
                        # for flow helpers
                        "helper_id": entry_id,
                    },
                )
            assert update_data.get("updated") is True
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_get_integration_include_flow_options(self, mcp_client, ha_client):
        """include_flow="options" previews the options form as Core gives it.

        The demo entry's options flow opens with form ``options_1``. Where
        Core's own flow tool formats it (through the component), a field
        carries Core's ``data`` label and its ``data_description`` help text
        where Core has one, read here from Core's translations.
        """
        translations = await ha_client.send_websocket_message(
            {
                "type": "frontend/get_translations",
                "language": "en",
                "category": "options",
                "integration": ["demo"],
            }
        )
        resources = translations["result"]["resources"]
        step = "component.demo.options.step.options_1"
        label = resources.get(f"{step}.data.bool")
        assert label, "Core serves a label for the demo options field"

        async with MCPAssertions(mcp_client) as mcp:
            list_data = await mcp.call_tool_success(
                "ha_get_integration", {"domain": "demo"}
            )
            entry = next(e for e in list_data["entries"] if e.get("supports_options"))
            data = await mcp.call_tool_success(
                "ha_get_integration",
                {"entry_id": entry["entry_id"], "include_flow": "options"},
            )

        preview = data["flow_preview"]
        assert (preview["type"], preview["step_id"]) == ("form", "options_1")
        if not component_surface_available():
            assert "bool" in {f["name"] for f in preview["data_schema"]}
            return
        fields = {f["name"]: f for f in preview["fields"]}
        assert fields["bool"]["label"] == label
        assert fields["bool"].get("description") == resources.get(
            f"{step}.data_description.bool"
        )

    async def test_create_group_helper_missing_menu_selection(self, mcp_client):
        """Answering a group helper's menu with config is refused by Home
        Assistant, and the flow stays open at its menu, whose sub-types the
        flow_id reads back (issue #1186)."""
        config = {"name": "my_group", "entities": []}  # no menu_choice

        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_config_set_helper", {"helper_type": "group", "config": config}
            )
            try:
                assert data.get("flow_id"), data
                shown = await mcp.call_tool_success(
                    "ha_config_set_helper",
                    {"helper_type": "group", "flow_id": data["flow_id"]},
                )
                assert shown["step"]["type"] == "menu", shown
                assert "light" in shown["step"]["menu_options"], shown
            finally:
                await safe_call_tool(
                    mcp_client,
                    "ha_config_set_helper",
                    {
                        "helper_type": "group",
                        "flow_id": data.get("flow_id"),
                        "abort": True,
                    },
                )


@pytest.mark.asyncio
@pytest.mark.config
@pytest.mark.slow
class TestRemoveHelperByEntity:
    """ha_remove_helpers_integrations with an entity_id and no helper_type."""

    async def test_entity_id_alone_removes_its_helper(self, mcp_client):
        """The entity's registry entry names the helper, so the caller need not
        know which helper type created it."""
        async with MCPAssertions(mcp_client) as mcp:
            created = await mcp.call_tool_success(
                "ha_config_set_helper",
                {
                    "helper_type": "min_max",
                    "config": {
                        "name": "test_remove_by_entity_e2e",
                        "entity_ids": ["sensor.demo_temperature"],
                        "type": "max",
                    },
                },
            )
        entry_id = created["entry_id"]
        try:
            entity_ids = created.get("entity_ids") or []
            assert entity_ids, f"No entity_ids in response: {created}"
            await wait_for_tool_result(
                mcp_client,
                tool_name="ha_get_state",
                arguments={"entity_id": entity_ids[0]},
                predicate=lambda d: d.get("data", {}).get("entity_id") == entity_ids[0],
                description="min_max helper entity is queryable",
            )
            async with MCPAssertions(mcp_client) as mcp:
                removed = await mcp.call_tool_success(
                    "ha_remove_helpers_integrations",
                    {"target": entity_ids[0], "confirm": True},
                )
            assert removed["entry_id"] == entry_id
            assert removed["helper_type"] == "min_max"
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_remove_helpers_integrations",
                {"target": entry_id, "confirm": True},
            )

    async def test_entity_of_a_non_helper_integration_is_refused(self, mcp_client):
        """An entity of a non-helper integration (sun) is refused instead of
        deleting that integration's config entry."""
        target = "sensor.sun_next_dawn"
        async with MCPAssertions(mcp_client) as mcp:
            refused = await mcp.call_tool_failure(
                "ha_remove_helpers_integrations",
                {"target": target, "confirm": True},
            )
            assert refused.get("error", {}).get("code") == (
                "VALIDATION_INVALID_PARAMETER"
            )
            still_there = await mcp.call_tool_success(
                "ha_get_entity", {"entity_id": target}
            )
        assert still_there["entity_entry"]["platform"] == "sun"
