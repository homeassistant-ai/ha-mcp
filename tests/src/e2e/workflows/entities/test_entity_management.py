"""
E2E tests for entity management tools.
"""

import logging
import uuid

import pytest

from ...utilities.assertions import (
    MCPAssertions,
    assert_mcp_success,
    safe_call_tool,
)
from ...utilities.cleanup import (
    TestEntityCleaner as EntityCleaner,
)
from ...utilities.core_tools import core_tools_expected

logger = logging.getLogger(__name__)


@pytest.mark.asyncio
@pytest.mark.registry
class TestEntityManagement:
    """Test entity management operations."""

    async def test_set_entity_assign_area(self, mcp_client, cleanup_tracker):
        """Test assigning an entity to an area using ha_set_entity."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper for entity
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Set Entity Area Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        logger.info(f"Created test entity: {entity_id}")

        # Create a test area
        area_result = await mcp_client.call_tool(
            "ha_set_area_or_floor",
            {"kind": "area", "name": "E2E Test Room", "icon": "mdi:room"},
        )
        area_data = assert_mcp_success(area_result, "Create test area")
        area_id = area_data.get("area_id")
        cleanup_tracker.track("area", area_id)

        logger.info(f"Created test area: {area_id}")

        # Assign entity to area
        update_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "area_id": area_id},
        )
        update_data = assert_mcp_success(update_result, "Assign entity to area")
        assert update_data.get("entity_entry", {}).get("area_id") == area_id, (
            f"Area not assigned: {update_data}"
        )

        logger.info(f"Entity assigned to area: {area_id}")

        # Cleanup
        await cleaner.cleanup_all()
        await mcp_client.call_tool(
            "ha_remove_area_or_floor", {"kind": "area", "id": area_id}
        )

    async def test_set_entity_clear_area(self, mcp_client, cleanup_tracker):
        """Test clearing area assignment using empty string."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Clear Area Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Create and assign to area
        area_result = await mcp_client.call_tool(
            "ha_set_area_or_floor",
            {"kind": "area", "name": "E2E Clear Area Room", "icon": "mdi:room"},
        )
        area_data = assert_mcp_success(area_result, "Create test area")
        area_id = area_data.get("area_id")
        cleanup_tracker.track("area", area_id)

        # Assign entity to area first
        await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "area_id": area_id},
        )

        # Clear area using empty string
        clear_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "area_id": ""},
        )
        clear_data = assert_mcp_success(clear_result, "Clear entity area")
        assert clear_data.get("entity_entry", {}).get("area_id") is None, (
            f"Area not cleared: {clear_data}"
        )

        logger.info("Area assignment cleared successfully")

        # Cleanup
        await cleaner.cleanup_all()
        await mcp_client.call_tool(
            "ha_remove_area_or_floor", {"kind": "area", "id": area_id}
        )

    async def test_set_entity_name_and_icon(self, mcp_client, cleanup_tracker):
        """Test updating entity name and icon."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Name Icon Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Update name and icon
        update_result = await mcp_client.call_tool(
            "ha_set_entity",
            {
                "entity_id": entity_id,
                "name": "Custom Display Name",
                "icon": "mdi:lightbulb",
            },
        )
        update_data = assert_mcp_success(update_result, "Update name and icon")

        entity_entry = update_data.get("entity_entry", {})
        assert entity_entry.get("name") == "Custom Display Name", (
            f"Name not updated: {entity_entry}"
        )
        assert entity_entry.get("icon") == "mdi:lightbulb", (
            f"Icon not updated: {entity_entry}"
        )

        logger.info("Name and icon updated successfully")

        # Clear name and icon using empty strings
        clear_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "name": "", "icon": ""},
        )
        clear_data = assert_mcp_success(clear_result, "Clear name and icon")

        cleared_entry = clear_data.get("entity_entry", {})
        assert cleared_entry.get("name") is None, f"Name not cleared: {cleared_entry}"
        assert cleared_entry.get("icon") is None, f"Icon not cleared: {cleared_entry}"

        logger.info("Name and icon cleared successfully")

        # Cleanup
        await cleaner.cleanup_all()

    async def test_set_entity_nonexistent(self, mcp_client):
        """Test error handling for non-existent entity in ha_set_entity."""
        data = await safe_call_tool(
            mcp_client,
            "ha_set_entity",
            {"entity_id": "sensor.nonexistent_entity_xyz", "name": "Test Name"},
        )
        assert not data.get("success", False), "Should fail for non-existent entity"
        assert data["error"]["code"] == "ENTITY_NOT_FOUND"

        logger.info("Non-existent entity error handling verified")

    async def test_set_entity_aliases(self, mcp_client, cleanup_tracker):
        """Test setting aliases as string lists."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Aliases Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Establish HA's own-name (null) alias explicitly so the preservation
        # check below does not depend on the registry's create-time default.
        seed_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "aliases": [None]},
        )
        seed_data = assert_mcp_success(seed_result, "Seed computed-name alias")
        assert seed_data.get("entity_entry", {}).get("aliases") == [None], (
            f"Computed-name alias not written: {seed_data}"
        )

        # Set aliases
        aliases = ["test alias one", "test alias two"]

        update_result = await mcp_client.call_tool(
            "ha_set_entity",
            {
                "entity_id": entity_id,
                "aliases": aliases,
            },
        )
        update_data = assert_mcp_success(update_result, "Set aliases")

        entity_entry = update_data.get("entity_entry", {})
        returned_aliases = entity_entry.get("aliases", [])

        # The null entry must survive a string-only alias write (#2495).
        # Order-insensitive: the component join may sort aliases.
        assert {a for a in returned_aliases if a is not None} == set(aliases), (
            f"Aliases mismatch: expected {aliases}, got {returned_aliases}"
        )
        assert None in returned_aliases, (
            f"Computed-name alias dropped: {returned_aliases}"
        )

        logger.info(f"Aliases set: {returned_aliases}")

        # Test clearing aliases with empty list
        clear_result = await mcp_client.call_tool(
            "ha_set_entity",
            {
                "entity_id": entity_id,
                "aliases": [],
            },
        )
        clear_data = assert_mcp_success(clear_result, "Clear aliases")

        cleared_entry = clear_data.get("entity_entry", {})
        cleared_aliases = cleared_entry.get("aliases", [])
        assert [a for a in cleared_aliases if a is not None] == [], (
            f"Aliases not cleared: {cleared_entry}"
        )
        assert None in cleared_aliases, (
            f"Computed-name alias dropped while clearing strings: {cleared_entry}"
        )

        # The switch is the only way to turn the own-name entry off, and back on.
        off_result = await mcp_client.call_tool(
            "ha_set_entity",
            {
                "entity_id": entity_id,
                "aliases": ["only this"],
                "use_entity_name_alias": False,
            },
        )
        off_data = assert_mcp_success(off_result, "Switch own-name alias off")
        assert off_data.get("entity_entry", {}).get("aliases") == ["only this"], (
            f"Own-name alias not removed: {off_data}"
        )

        on_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "use_entity_name_alias": True},
        )
        on_data = assert_mcp_success(on_result, "Switch own-name alias on")
        on_aliases = on_data.get("entity_entry", {}).get("aliases", [])
        assert None in on_aliases and "only this" in on_aliases, (
            f"Own-name alias not restored alongside strings: {on_data}"
        )

        logger.info("Aliases cleared successfully")

        # Cleanup
        await cleaner.cleanup_all()

    async def test_set_entity_enabled(self, mcp_client, cleanup_tracker):
        """Test disabling and enabling entity via enabled parameter."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Disable Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Disable entity using enabled=False
        disable_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "enabled": False},
        )
        disable_data = assert_mcp_success(disable_result, "Disable entity")
        assert disable_data.get("entity_entry", {}).get("disabled_by") == "user", (
            f"Entity not disabled: {disable_data}"
        )

        logger.info("Entity disabled via enabled=False")

        # Re-enable entity using enabled=True
        enable_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "enabled": True},
        )
        enable_data = assert_mcp_success(enable_result, "Enable entity")
        assert enable_data.get("entity_entry", {}).get("disabled_by") is None, (
            f"Entity not enabled: {enable_data}"
        )

        logger.info("Entity enabled via enabled=True")

        # Cleanup
        await cleaner.cleanup_all()

    async def test_set_entity_script_registry_disable(self, mcp_client) -> None:
        """Registry-disables and re-enables a script entity: the registry is a
        script's only disable, Home Assistant has no script enable service."""
        cleaner = EntityCleaner(mcp_client)
        # Core restores a deleted entry's disabled state on a recreated id, so
        # each run uses its own.
        script_id = f"e2e_registry_disable_{uuid.uuid4().hex[:8]}"
        entity_id = f"script.{script_id}"
        try:
            create_result = await mcp_client.call_tool(
                "ha_config_set_script",
                {
                    "script_id": script_id,
                    "config": {
                        "alias": "E2E Registry Disable Script",
                        "sequence": [{"delay": {"seconds": 1}}],
                    },
                },
            )
            assert_mcp_success(create_result, "Create test script")
            cleaner.track_entity("script", entity_id)

            disable_result = await mcp_client.call_tool(
                "ha_set_entity", {"entity_id": entity_id, "enabled": False}
            )
            disable_data = assert_mcp_success(disable_result, "Disable script")
            assert disable_data.get("entity_entry", {}).get("disabled_by") == "user", (
                f"Script not disabled: {disable_data}"
            )

            enable_result = await mcp_client.call_tool(
                "ha_set_entity", {"entity_id": entity_id, "enabled": True}
            )
            enable_data = assert_mcp_success(enable_result, "Enable script")
            assert enable_data.get("entity_entry", {}).get("disabled_by") is None, (
                f"Script not enabled: {enable_data}"
            )
        finally:
            await cleaner.cleanup_all()

    async def test_set_entity_hidden(self, mcp_client, cleanup_tracker):
        """Test hiding and unhiding entity via hidden parameter."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Hidden Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Hide entity using hidden=True
        hide_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "hidden": True},
        )
        hide_data = assert_mcp_success(hide_result, "Hide entity")
        assert hide_data.get("entity_entry", {}).get("hidden_by") == "user", (
            f"Entity not hidden: {hide_data}"
        )

        logger.info("Entity hidden via hidden=True")

        # Unhide entity using hidden=False
        unhide_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "hidden": False},
        )
        unhide_data = assert_mcp_success(unhide_result, "Unhide entity")
        assert unhide_data.get("entity_entry", {}).get("hidden_by") is None, (
            f"Entity not unhidden: {unhide_data}"
        )

        logger.info("Entity unhidden via hidden=False")

        # Cleanup
        await cleaner.cleanup_all()

    async def test_get_entity_single(self, mcp_client, ha_client, cleanup_tracker):
        """Test ha_get_entity with single entity lookup and full field verification."""
        cleaner = EntityCleaner(mcp_client)

        # Create test helper
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Get Entity Test",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id)

        # Create a test area
        area_result = await mcp_client.call_tool(
            "ha_set_area_or_floor",
            {"kind": "area", "name": "E2E Get Entity Room", "icon": "mdi:room"},
        )
        area_data = assert_mcp_success(area_result, "Create test area")
        area_id = area_data.get("area_id")
        cleanup_tracker.track("area", area_id)

        # Seed HA's own-name (null) alias so the read below proves it survives
        # a string-only alias write (#2495).
        seed_result = await mcp_client.call_tool(
            "ha_set_entity",
            {"entity_id": entity_id, "aliases": [None]},
        )
        assert_mcp_success(seed_result, "Seed computed-name alias")

        # Set properties using ha_set_entity
        test_aliases = ["test alias", "another alias"]
        await mcp_client.call_tool(
            "ha_set_entity",
            {
                "entity_id": entity_id,
                "area_id": area_id,
                "name": "Custom Get Entity Name",
                "icon": "mdi:lightbulb",
                "aliases": test_aliases,
            },
        )

        # Call ha_get_entity with single entity_id
        get_result = await mcp_client.call_tool(
            "ha_get_entity",
            {
                "entity_id": entity_id,
                "include": ["details"],
                "related_type": "all",
            },
        )
        get_data = assert_mcp_success(get_result, "Get single entity")

        # Core has these tools from 2027.1; before, a warning names each.
        expected = await core_tools_expected(ha_client)
        for part in ("details", "related_items"):
            if expected:
                assert part in get_data, get_data
            else:
                assert any(
                    warning.startswith(f"{part} unavailable")
                    and ("2027.1" in warning or "ha_mcp_tools" in warning)
                    for warning in get_data["warnings"]
                ), get_data

        # Verify response structure
        assert get_data.get("entity_id") == entity_id, f"entity_id mismatch: {get_data}"
        assert "entity_entry" in get_data, f"Missing entity_entry: {get_data}"

        entity_entry = get_data["entity_entry"]

        # Verify all expected fields
        assert entity_entry.get("entity_id") == entity_id, (
            f"entity_entry.entity_id mismatch: {entity_entry}"
        )
        assert entity_entry.get("name") == "Custom Get Entity Name", (
            f"name mismatch: {entity_entry}"
        )
        assert entity_entry.get("icon") == "mdi:lightbulb", (
            f"icon mismatch: {entity_entry}"
        )
        assert entity_entry.get("area_id") == area_id, (
            f"area_id mismatch: {entity_entry}"
        )

        # Verify disabled_by/hidden_by
        assert entity_entry.get("disabled_by") is None, (
            f"disabled_by should be None: {entity_entry}"
        )
        assert entity_entry.get("hidden_by") is None, (
            f"hidden_by should be None: {entity_entry}"
        )

        # Verify aliases
        returned_aliases = entity_entry.get("aliases", [])
        # The entity's own name rides along as a null entry (#2495).
        assert {a for a in returned_aliases if a is not None} == set(test_aliases), (
            f"aliases mismatch: expected {test_aliases}, got {returned_aliases}"
        )
        assert None in returned_aliases, (
            f"Computed-name alias dropped: {returned_aliases}"
        )

        logger.info("Single entity lookup verified with all fields")

        # Cleanup
        await cleaner.cleanup_all()
        await mcp_client.call_tool(
            "ha_remove_area_or_floor", {"kind": "area", "id": area_id}
        )

    async def test_get_entity_multiple(self, mcp_client, cleanup_tracker):
        """Test ha_get_entity with multiple entities returns list response."""
        cleaner = EntityCleaner(mcp_client)

        # Create first test helper
        create_result1 = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Get Entity Multi 1",
                "icon": "mdi:numeric-1",
            },
        )
        data1 = assert_mcp_success(create_result1, "Create first test entity")
        entity_id1 = data1.get("entity_id") or f"input_boolean.{data1['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id1)

        # Create second test helper
        create_result2 = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Get Entity Multi 2",
                "icon": "mdi:numeric-2",
            },
        )
        data2 = assert_mcp_success(create_result2, "Create second test entity")
        entity_id2 = data2.get("entity_id") or f"input_boolean.{data2['data']['id']}"
        cleaner.track_entity("input_boolean", entity_id2)

        # Call ha_get_entity with list of 2 entity_ids
        get_result = await mcp_client.call_tool(
            "ha_get_entity",
            {"entity_id": [entity_id1, entity_id2]},
        )
        get_data = assert_mcp_success(get_result, "Get multiple entities")

        # Verify response structure
        assert get_data.get("count") == 2, f"Expected count=2, got: {get_data}"
        assert "entity_entries" in get_data, f"Missing entity_entries: {get_data}"

        entity_entries = get_data["entity_entries"]
        assert len(entity_entries) == 2, f"Expected 2 entries, got: {entity_entries}"

        # Verify both entities are present
        returned_entity_ids = {e.get("entity_id") for e in entity_entries}
        assert entity_id1 in returned_entity_ids, (
            f"entity_id1 missing: {entity_entries}"
        )
        assert entity_id2 in returned_entity_ids, (
            f"entity_id2 missing: {entity_entries}"
        )

        # Verify each entry has expected fields
        for entry in entity_entries:
            assert "entity_id" in entry, f"Missing entity_id: {entry}"
            assert "name" in entry, f"Missing name: {entry}"
            assert "icon" in entry, f"Missing icon: {entry}"
            assert "area_id" in entry, f"Missing area_id: {entry}"
            assert "disabled_by" in entry, f"Missing disabled_by: {entry}"
            assert "hidden_by" in entry, f"Missing hidden_by: {entry}"
            assert "aliases" in entry, f"Missing aliases: {entry}"

        logger.info("Multiple entity lookup verified")

        # Cleanup
        await cleaner.cleanup_all()

    async def test_get_entity_nonexistent(self, mcp_client):
        """Test error handling for non-existent entity in ha_get_entity."""
        data = await MCPAssertions(mcp_client).call_tool_failure(
            "ha_get_entity", {"entity_id": "sensor.nonexistent_entity_xyz"}
        )

        assert data["error"]["code"] == "ENTITY_NOT_FOUND", data
        assert data["error"]["suggestions"], data

        logger.info("Non-existent entity error handling verified")

    async def test_get_entity_empty_list(self, mcp_client):
        """Test ha_get_entity with empty list returns empty result."""
        result = await mcp_client.call_tool(
            "ha_get_entity",
            {"entity_id": []},
        )
        data = assert_mcp_success(result, "Get entity with empty list")

        assert data.get("count") == 0, f"Expected count=0, got: {data}"
        assert data.get("entity_entries") == [], (
            f"Expected empty entity_entries: {data}"
        )
        assert "message" not in data, f"Unexpected message next to count: {data}"

        logger.info("Empty list handling verified")

    async def test_get_entity_partial_failure(self, mcp_client, cleanup_tracker):
        """Test ha_get_entity with mix of valid/invalid entities returns partial results."""
        cleaner = EntityCleaner(mcp_client)

        # Create one valid test entity
        create_result = await mcp_client.call_tool(
            "ha_config_set_helper",
            {
                "helper_type": "input_boolean",
                "name": "E2E Get Entity Partial",
                "icon": "mdi:test-tube",
            },
        )
        data = assert_mcp_success(create_result, "Create test entity")
        valid_entity_id = data.get("entity_id") or f"input_boolean.{data['data']['id']}"
        cleaner.track_entity("input_boolean", valid_entity_id)

        nonexistent_entity_id = "sensor.nonexistent_partial_test"

        # Call ha_get_entity with mix of valid and invalid
        get_result = await mcp_client.call_tool(
            "ha_get_entity",
            {"entity_id": [valid_entity_id, nonexistent_entity_id]},
        )
        get_data = assert_mcp_success(get_result, "Get entity partial success")

        # Verify partial success
        assert get_data.get("count") == 1, (
            f"Expected count=1 (partial), got: {get_data}"
        )

        entity_entries = get_data.get("entity_entries", [])
        assert len(entity_entries) == 1, f"Expected 1 entry: {entity_entries}"
        assert entity_entries[0].get("entity_id") == valid_entity_id, (
            f"Valid entity not in results: {entity_entries}"
        )

        # Verify errors array has the invalid entity
        errors = get_data.get("errors", [])
        assert len(errors) == 1, f"Expected 1 error: {errors}"
        assert errors[0].get("entity_id") == nonexistent_entity_id, (
            f"Nonexistent entity not in errors: {errors}"
        )

        logger.info("Partial failure handling verified")

        # Cleanup
        await cleaner.cleanup_all()


@pytest.mark.registry
class TestSetEntityNegativeInputs:
    """Negative-input tests for ha_set_entity.

    All cases but the unknown area exercise MCP-layer pre-flight guards — no
    write is sent.
    """

    async def test_set_entity_empty_list_rejected(self, mcp_client) -> None:
        """Rejects an empty entity_id list before any registry call is made."""
        data = await safe_call_tool(
            mcp_client,
            "ha_set_entity",
            {"entity_id": [], "name": "Test"},
        )
        assert not data.get("success", False)
        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"

    async def test_set_entity_bulk_with_single_param_rejected(self, mcp_client) -> None:
        """Rejects bulk operation when a single-entity parameter is provided."""
        data = await safe_call_tool(
            mcp_client,
            "ha_set_entity",
            {"entity_id": ["light.a", "light.b"], "name": "Shared Name"},
        )
        assert not data.get("success", False)
        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"

    async def test_set_entity_unknown_area_rejected(
        self,
        mcp_client,
    ) -> None:
        """Core refuses an unknown area on the registry write."""
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_set_entity",
                # Registered: Core checks the registry entry before the area.
                {"entity_id": "light.bed_light", "area_id": "unknown_area_id"},
            )

        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert data["ha_error_code"] == "invalid_info"
        assert any("ha_list_floors_areas" in s for s in data["error"]["suggestions"])

    async def test_set_entity_invalid_label_rejected(self, mcp_client) -> None:
        """Rejects unknown labels: Core drops them and answers success."""
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_set_entity",
                {"entity_id": "sun.sun", "labels": ["unknown_label_id"]},
            )

        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
        assert data["unknown_labels"] == ["unknown_label_id"]

    async def test_set_entity_automation_disable_rejected(self, mcp_client) -> None:
        """Rejects registry-disabling an automation entity.

        Introduced in #796: automation entities cannot be registry-disabled via
        ha_set_entity(enabled=False) because it removes them from the state machine.
        Use ha_config_set_automation(entity_id=..., enabled=False) instead.
        """
        data = await safe_call_tool(
            mcp_client,
            "ha_set_entity",
            {"entity_id": "automation.test_automation", "enabled": False},
        )
        assert not data.get("success", False)
        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"

    async def test_a_vacuum_room_mapped_to_an_area_reads_back(
        self, mcp_client, ha_client
    ) -> None:
        """Core has the tools from 2027.1, reached through the component; without
        either, the refusal says which is missing and nothing is written."""
        vacuum = "vacuum.demo_vacuum_0_ground_floor"
        areas = [{"area_id": "kitchen", "segment_ids": ["kitchen"]}]
        rooms = {"entity_id": vacuum, "include": ["vacuum_segments"]}
        write = {"entity_id": vacuum, "vacuum_areas": areas}
        async with MCPAssertions(mcp_client) as mcp:
            before = await mcp.call_tool_success("ha_get_entity", rooms)
            if not await core_tools_expected(ha_client):
                # Beside what the entry read itself warns of without the component.
                [reason] = [w for w in before["warnings"] if "vacuum_segments" in w]
                assert "2027.1" in reason or "ha_mcp_tools" in reason
                error = (await mcp.call_tool_failure("ha_set_entity", write))["error"]
                assert (
                    "2027.1" in error["message"]
                    or error["code"] == "COMPONENT_NOT_INSTALLED"
                ), error
                return
            # Core leaves the key out while no room is mapped.
            mapped = before["vacuum_segments"].get("areas", [])
            try:
                await mcp.call_tool_success("ha_set_entity", write)
                read = await mcp.call_tool_success("ha_get_entity", rooms)
                assert read["vacuum_segments"]["areas"] == areas
            finally:
                await mcp.call_tool_success(
                    "ha_set_entity", {"entity_id": vacuum, "vacuum_areas": mapped}
                )

    async def test_set_entity_invalid_assistant_rejected(self, mcp_client) -> None:
        """Rejects expose_to with an unrecognised assistant ID."""
        data = await safe_call_tool(
            mcp_client,
            "ha_set_entity",
            {"entity_id": "light.test", "expose_to": {"unknown_assistant": True}},
        )
        assert not data.get("success", False)
        assert data["error"]["code"] == "VALIDATION_INVALID_PARAMETER"
