"""
End-to-End tests for Home Assistant Dashboard Management.

This test suite validates the complete lifecycle of Home Assistant dashboards including:
- Dashboard listing and discovery
- Dashboard creation with metadata and initial config
- Dashboard configuration retrieval and updates
- Dashboard metadata updates
- Dashboard deletion and cleanup
- Strategy-based dashboard support
- Error handling and validation
- Edge cases (url_path validation, default dashboard, etc.)

Each test uses real Home Assistant API calls via the MCP server to ensure
production-level functionality and compatibility.
"""

import ast
import json
import logging
from typing import Any
from uuid import uuid4

import pytest

# Import test utilities
from ...utilities.assertions import MCPAssertions, extract_error_message, safe_call_tool
from ...utilities.cleanup import CleanupSteps

# Set up logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def parse_mcp_result(result) -> dict[str, Any]:
    """Parse MCP result from tool response."""
    # Same passthrough contract as the shared utilities.assertions helper:
    # an already-parsed dict comes back unchanged.
    if isinstance(result, dict):
        return result
    try:
        if hasattr(result, "content") and result.content:
            response_text = str(result.content[0].text)
            try:
                return json.loads(response_text)
            except json.JSONDecodeError:
                # Try Python literal evaluation (safe alternative to eval)
                try:
                    fixed_text = (
                        response_text.replace("true", "True")
                        .replace("false", "False")
                        .replace("null", "None")
                    )
                    return ast.literal_eval(fixed_text)
                except SyntaxError, ValueError:
                    return {"raw_response": response_text, "parse_error": True}

        return {
            "content": str(result.content[0])
            if hasattr(result, "content")
            else str(result)
        }
    except Exception as e:  # noqa: BLE001
        logger.warning(f"Failed to parse MCP result: {e}")
        return {"error": "Failed to parse result", "exception": str(e)}


class TestDashboardLifecycle:
    """Test complete dashboard CRUD lifecycle."""

    async def test_basic_dashboard_lifecycle(self, mcp_client):
        """Test create, read, update, delete dashboard workflow."""
        logger.info("Starting basic dashboard lifecycle test")
        mcp = MCPAssertions(mcp_client)

        # 1. Create dashboard with initial config
        logger.info("Creating test dashboard...")
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-e2e-dashboard",
                "title": "E2E Test Dashboard",
                "icon": "mdi:test-tube",
                "config": {
                    "views": [
                        {
                            "title": "Test View",
                            "cards": [{"type": "markdown", "content": "Test"}],
                        }
                    ]
                },
            },
        )
        assert create_data["success"] is True
        assert create_data["action"] in ["create", "set"]
        assert (
            create_data.get("dashboard_created") is True
            or create_data.get("action") == "create"
        )

        # Extract dashboard ID for later operations
        dashboard_id = create_data.get("dashboard_id")
        assert dashboard_id is not None, "Dashboard creation should return dashboard_id"

        # Small delay for HA to process

        # 2. List dashboards - verify exists
        logger.info("Listing dashboards...")
        list_data = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"list_only": True}
        )
        assert list_data["success"] is True
        assert any(
            d.get("url_path") == "test-e2e-dashboard"
            for d in list_data.get("dashboards", [])
        )

        # 3. Get dashboard config
        logger.info("Getting dashboard config...")
        get_data = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"url_path": "test-e2e-dashboard"}
        )
        assert get_data["success"] is True
        assert "config" in get_data
        assert "views" in get_data["config"]

        # 4. Replacing a saved config needs its hash: refused without one,
        # leaving the config unchanged
        logger.info("Updating dashboard config...")
        replacement = {
            "views": [
                {
                    "title": "Updated View",
                    "cards": [
                        {"type": "markdown", "content": "Updated content"},
                        {"type": "markdown", "content": "Second card"},
                    ],
                }
            ]
        }
        await mcp.call_tool_failure(
            "ha_config_set_dashboard",
            {
                "url_path": "test-e2e-dashboard",
                "title": "Must not apply",
                "config": replacement,
            },
            expected_error="requires its current config_hash",
        )
        unchanged = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"url_path": "test-e2e-dashboard"}
        )
        assert unchanged["config_hash"] == get_data["config_hash"]
        update_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-e2e-dashboard",
                "config": replacement,
                "config_hash": get_data["config_hash"],
            },
        )
        assert update_data["success"] is True

        # force_replace overwrites deliberately without a hash
        forced = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-e2e-dashboard",
                "config": {"views": [{"title": "Forced", "cards": []}]},
                "force_replace": True,
            },
        )
        assert forced["config_updated"] is True

        # 5. Update metadata (change title) via ha_config_set_dashboard
        logger.info("Updating dashboard metadata...")
        meta_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-e2e-dashboard", "title": "Updated E2E Dashboard"},
        )
        assert meta_data["success"] is True
        assert meta_data.get("metadata_updated") is True

        # 6. Delete dashboard
        logger.info("Deleting test dashboard...")
        delete_data = await mcp.call_tool_success(
            "ha_config_delete_dashboard", {"url_path": dashboard_id}
        )
        assert delete_data["success"] is True

        # 7. Verify deletion
        list_after_data = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"list_only": True}
        )
        assert not any(
            d.get("url_path") == "test-e2e-dashboard"
            for d in list_after_data.get("dashboards", [])
        )

        logger.info("Basic dashboard lifecycle test completed successfully")

    async def test_settings_home_assistant_keeps_beside_a_dashboard(self, mcp_client):
        """A path without a hyphen, the default dashboard and the built-in
        Overview's preferences are written and read back."""
        path = f"e2e{uuid4().hex[:8]}"
        favorites = {"favorite_entities": ["sun.sun"]}
        restore: dict[str, Any] = {}
        async with MCPAssertions(mcp_client) as mcp:
            try:
                created = await mcp.call_tool_success(
                    "ha_config_set_dashboard",
                    {
                        "url_path": path,
                        "title": "E2E Default",
                        "allow_single_word": True,
                        "set_default": True,
                    },
                )
                assert created["default_panel"] == path
                saved = await mcp.call_tool_success(
                    "ha_config_set_dashboard",
                    {"url_path": "home", "overview_preferences": favorites},
                )
                restore = saved["previous"]["overview_preferences"] or {}
                read = await mcp.call_tool_success(
                    "ha_config_get_dashboard", {"url_path": "home"}
                )
                assert read["overview_preferences"] == favorites
            finally:
                with CleanupSteps() as cleanup:
                    with cleanup.step():
                        await mcp.call_tool_success(
                            "ha_config_set_dashboard",
                            {
                                "url_path": "home",
                                "overview_preferences": restore,
                                "set_default": True,
                            },
                        )
                    with cleanup.step():
                        await safe_call_tool(
                            mcp_client, "ha_config_delete_dashboard", {"url_path": path}
                        )

    @pytest.mark.requires_component_surface
    async def test_taking_control_of_a_strategy_dashboard(self, mcp_client):
        """The first call returns the frontend's notice, the second replaces
        the strategy."""
        path = f"e2e-strategy-{uuid4().hex[:8]}"
        own = {"views": [{"title": "Mine", "cards": []}]}
        async with MCPAssertions(mcp_client) as mcp:
            try:
                await mcp.call_tool_success(
                    "ha_config_set_dashboard",
                    {
                        "url_path": path,
                        "title": "E2E Strategy",
                        "config": {"strategy": {"type": "home"}},
                    },
                )
                read = await mcp.call_tool_success(
                    "ha_config_get_dashboard", {"url_path": path}
                )
                edit = {
                    "url_path": path,
                    "config": own,
                    "config_hash": read["config_hash"],
                }
                notice = await mcp.call_tool_failure("ha_config_set_dashboard", edit)
                assert "take_control" in notice["error"]["suggestion"]
                await mcp.call_tool_success(
                    "ha_config_set_dashboard", {**edit, "take_control": True}
                )
                after = await mcp.call_tool_success(
                    "ha_config_get_dashboard", {"url_path": path}
                )
                assert after["config"] == own
            finally:
                await safe_call_tool(
                    mcp_client, "ha_config_delete_dashboard", {"url_path": path}
                )

    async def test_strategy_based_dashboard(self, mcp_client):
        """Test creating strategy-based dashboard (auto-generated)."""
        logger.info("Starting strategy-based dashboard test")
        mcp = MCPAssertions(mcp_client)

        # Create dashboard with strategy config
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-strategy-dashboard",
                "title": "Strategy Test",
                "config": {"strategy": {"type": "home", "favorite_entities": []}},
            },
        )
        assert create_data["success"] is True
        dashboard_id = create_data.get("dashboard_id")
        assert dashboard_id is not None

        # Verify it exists
        list_data = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"list_only": True}
        )
        assert any(
            d.get("url_path") == "test-strategy-dashboard"
            for d in list_data.get("dashboards", [])
        )

        # Cleanup
        await mcp.call_tool_success(
            "ha_config_delete_dashboard", {"url_path": dashboard_id}
        )

        logger.info("Strategy-based dashboard test completed successfully")

    async def test_url_path_validation(self, mcp_client):
        """Test that 'lovelace' and 'default' are not rejected by hyphen validation (#591)."""
        logger.info("Starting default dashboard hyphen validation test")
        mcp = MCPAssertions(mcp_client)

        # "lovelace" should NOT be rejected by the hyphen validation
        # (it may fail for other reasons on fresh HA, but not the hyphen check)
        data = await safe_call_tool(
            mcp_client,
            "ha_config_set_dashboard",
            {"url_path": "lovelace", "title": "Default Dashboard"},
        )
        # The key assertion: error must NOT be about hyphens
        if not data.get("success", False):
            error_msg = extract_error_message(data)
            assert "hyphen" not in error_msg.lower(), (
                f"'lovelace' should not be rejected by hyphen validation, got: {error_msg}"
            )

        # "default" alias should also not be rejected by hyphen validation
        data = await safe_call_tool(
            mcp_client,
            "ha_config_set_dashboard",
            {"url_path": "default", "title": "Default Dashboard"},
        )
        if not data.get("success", False):
            error_msg = extract_error_message(data)
            assert "hyphen" not in error_msg.lower(), (
                f"'default' should not be rejected by hyphen validation, got: {error_msg}"
            )

        # The seeded Map dashboard is a real storage dashboard whose url_path
        # predates the creation-only hyphen rule. Exact-path updates must work
        # without being reported as identifier canonicalization.
        data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "map", "title": "Map"},
        )
        assert data["success"] is True
        assert data["action"] == "update"
        assert data["url_path"] == "map"
        assert data["metadata_updated"] is True
        assert "resolved_from" not in data

        # A new hyphenless url_path is rejected by Core's own create rule,
        # whose message the tool relays.
        await mcp.call_tool_failure(
            "ha_config_set_dashboard",
            {"url_path": "nodash", "title": "Invalid Dashboard"},
            expected_error="Url path needs to contain a hyphen (-)",
        )

        logger.info("Default dashboard hyphen validation test completed successfully")

    async def test_partial_metadata_update(self, mcp_client):
        """Test updating only some metadata fields."""
        logger.info("Starting partial metadata update test")
        mcp = MCPAssertions(mcp_client)

        # Create dashboard
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-partial-update", "title": "Original Title"},
        )
        dashboard_id = create_data.get("dashboard_id")
        assert dashboard_id is not None

        # Update only title via ha_config_set_dashboard
        meta_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-partial-update", "title": "New Title"},
        )
        assert meta_data["success"] is True
        assert meta_data.get("metadata_updated") is True

        # Cleanup
        await mcp.call_tool_success(
            "ha_config_delete_dashboard", {"url_path": dashboard_id}
        )

        logger.info("Partial metadata update test completed successfully")

    async def test_dashboard_without_initial_config_can_be_populated(self, mcp_client):
        """A dashboard created without config accepts its first full config later."""
        logger.info("Starting dashboard without config test")
        mcp = MCPAssertions(mcp_client)
        replacement = {
            "views": [
                {
                    "title": "Populated",
                    "cards": [{"type": "markdown", "content": "First config"}],
                }
            ]
        }

        # Create dashboard without config
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-no-config", "title": "No Config Dashboard"},
        )
        assert create_data["success"] is True
        dashboard_id = create_data.get("dashboard_id")
        assert dashboard_id is not None

        try:
            # Verify the metadata-only dashboard exists before its config does.
            list_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"list_only": True}
            )
            assert any(
                d.get("url_path") == "test-no-config"
                for d in list_data.get("dashboards", [])
            )
            # Core has no config for it yet; the dashboard still exists.
            empty_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-no-config"}
            )
            assert empty_data["stored_config"] is False
            assert empty_data["config"] is None

            update_data = await mcp.call_tool_success(
                "ha_config_set_dashboard",
                {"url_path": "test-no-config", "config": replacement},
            )
            assert update_data["action"] == "update"
            assert update_data["config_updated"] is True

            get_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-no-config"}
            )
            assert get_data["config"] == replacement
        finally:
            await safe_call_tool(
                mcp_client, "ha_config_delete_dashboard", {"url_path": dashboard_id}
            )

        logger.info("Dashboard without config test completed successfully")

    async def test_metadata_update_via_set_dashboard(self, mcp_client):
        """Test updating dashboard metadata via ha_config_set_dashboard."""
        logger.info("Starting metadata update via set_dashboard test")
        mcp = MCPAssertions(mcp_client)

        # Create dashboard
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-meta-via-set", "title": "Original Title"},
        )
        dashboard_id = create_data.get("dashboard_id")
        assert dashboard_id is not None

        # Update title without changing config
        meta_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-meta-via-set", "title": "Updated Title"},
        )
        assert meta_data["success"] is True
        assert meta_data.get("metadata_updated") is True

        # Cleanup
        await mcp.call_tool_success(
            "ha_config_delete_dashboard", {"url_path": dashboard_id}
        )

        logger.info("Metadata update via set_dashboard test completed successfully")

    async def test_empty_icon_clears_stored_dashboard_icon(
        self, mcp_client: Any
    ) -> None:
        """icon='' removes a stored icon instead of being ignored."""
        mcp = MCPAssertions(mcp_client)
        url_path = "test-icon-clear"

        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": url_path, "title": "Icon Clear", "icon": "mdi:home"},
        )

        async def stored_icon() -> Any:
            list_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"list_only": True}
            )
            row = next(
                d for d in list_data["dashboards"] if d.get("url_path") == url_path
            )
            return row.get("icon")

        try:
            assert await stored_icon() == "mdi:home"
            await mcp.call_tool_success(
                "ha_config_set_dashboard", {"url_path": url_path, "icon": ""}
            )
            assert await stored_icon() is None
        finally:
            await safe_call_tool(
                mcp_client, "ha_config_delete_dashboard", {"url_path": url_path}
            )


class TestDashboardErrorHandling:
    """Test error handling and edge cases."""

    async def test_get_nonexistent_dashboard(self, mcp_client):
        """An unknown dashboard is reported as not found, not as a failed call."""
        logger.info("Starting get nonexistent dashboard test")

        data = await MCPAssertions(mcp_client).call_tool_failure(
            "ha_config_get_dashboard",
            {"url_path": "nonexistent-dashboard-12345"},
        )
        assert data["error"]["code"] == "RESOURCE_NOT_FOUND"

        logger.info("Get nonexistent dashboard test completed successfully")

    async def test_delete_nonexistent_dashboard(self, mcp_client):
        """Test deleting non-existent dashboard raises ToolError with RESOURCE_NOT_FOUND."""
        logger.info("Starting delete nonexistent dashboard test")

        from ha_mcp._vendor.fastmcp.exceptions import ToolError

        with pytest.raises(ToolError) as exc_info:
            await mcp_client.call_tool(
                "ha_config_delete_dashboard",
                {"url_path": "nonexistent-dashboard-67890"},
            )

        data = json.loads(str(exc_info.value))
        assert data["success"] is False
        assert data["error"]["code"] == "RESOURCE_NOT_FOUND"

        logger.info("Delete nonexistent dashboard test completed successfully")


class TestDashboardIdentifierResolution:
    """E2E tests for #981 — get/set/delete accept both url_path and internal id."""

    async def test_delete_via_url_path(self, mcp_client):
        """Delete accepts the url_path form (was the new canonical param name)."""
        mcp = MCPAssertions(mcp_client)

        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {"url_path": "test-981-delete-by-url", "title": "Delete by url_path"},
        )

        delete_data = await mcp.call_tool_success(
            "ha_config_delete_dashboard", {"url_path": "test-981-delete-by-url"}
        )
        assert delete_data["success"] is True
        assert delete_data["url_path"] == "test-981-delete-by-url"

        list_after = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"list_only": True}
        )
        assert not any(
            d.get("url_path") == "test-981-delete-by-url"
            for d in list_after.get("dashboards", [])
        )

    async def test_get_via_internal_id_lazy_resolves(self, mcp_client):
        """Get with the internal dashboard id triggers the lazy resolver."""
        mcp = MCPAssertions(mcp_client)

        # Create dashboard so the resolver finds something to map.
        # url_path with hyphen → HA sanitises it to underscore for the internal id.
        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-981-get-by-id",
                "title": "Get by id",
                "config": {
                    "views": [{"cards": [{"type": "markdown", "content": "hi"}]}]
                },
            },
        )
        internal_id = create_data["dashboard_id"]
        assert internal_id != "test-981-get-by-id"  # resolver must do real work

        try:
            # Pass the internal id where url_path is expected — lazy fallback
            # in get Mode 3 resolves it and retries with the canonical url_path.
            get_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": internal_id}
            )
            assert get_data["success"] is True
            assert get_data["config"]["views"][0]["cards"][0]["content"] == "hi"
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-981-get-by-id"},
            )

    async def test_set_via_internal_id_pre_resolves(self, mcp_client):
        """Set with the internal id (no hyphen) updates the existing dashboard."""
        mcp = MCPAssertions(mcp_client)

        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-981-set-by-id",
                "title": "Set by id",
                "config": {
                    "views": [{"cards": [{"type": "markdown", "content": "v1"}]}]
                },
            },
        )
        internal_id = create_data["dashboard_id"]
        # Literal compare on the canonical id form — survives an HA-side
        # change of the slugify separator with a clearer failure message
        # than ``"-" not in internal_id``. Without the pre-resolver this
        # hyphenless id would reach Core as a new dashboard and be rejected.
        assert internal_id == "test_981_set_by_id"

        try:
            # Update via internal id — pre-resolver replaces it with url_path.
            update_data = await mcp.call_tool_success(
                "ha_config_set_dashboard",
                {
                    "url_path": internal_id,
                    "config": {
                        "views": [{"cards": [{"type": "markdown", "content": "v2"}]}]
                    },
                    "config_hash": create_data["config_hash"],
                },
            )
            assert update_data["success"] is True
            assert update_data["config_updated"] is True

            # Verify the canonical url_path now holds v2
            get_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-981-set-by-id"}
            )
            assert get_data["config"]["views"][0]["cards"][0]["content"] == "v2"
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-981-set-by-id"},
            )

    async def test_mixed_identifier_optimistic_locking(self, mcp_client):
        """config_hash from get(url_path) matches set(internal_id) — same content."""
        mcp = MCPAssertions(mcp_client)

        create_data = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-981-mixed-hash",
                "title": "Mixed identifier hash",
                "config": {
                    "views": [{"cards": [{"type": "markdown", "content": "x"}]}]
                },
            },
        )
        internal_id = create_data["dashboard_id"]

        try:
            # Read via url_path
            get_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-981-mixed-hash"}
            )
            config_hash = get_data["config_hash"]
            assert config_hash

            # Apply python_transform via the internal id — the set-tool's
            # pre-resolver maps the internal id to the canonical url_path
            # before the python_transform branch runs. The hash from the
            # url_path read must still validate because the underlying
            # config is the same.
            transform_data = await mcp.call_tool_success(
                "ha_config_set_dashboard",
                {
                    "url_path": internal_id,
                    "config_hash": config_hash,
                    "python_transform": (
                        "config['views'][0]['cards'][0]['content'] = 'transformed'"
                    ),
                },
            )
            assert transform_data["success"] is True
            assert transform_data["action"] == "python_transform"

            # Re-read and assert the transform actually wrote new content —
            # without this, a regression that turns the python_transform
            # branch into a no-op save (success-but-untouched) would still
            # pass. Mirrors the v1→v2 verification pattern in
            # test_set_via_internal_id_pre_resolves above.
            verify_data = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-981-mixed-hash"}
            )
            assert (
                verify_data["config"]["views"][0]["cards"][0]["content"]
                == "transformed"
            ), (
                "python_transform reported success but the persisted config "
                "did not change — likely no-op save regression"
            )
        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-981-mixed-hash"},
            )


class TestFindCard:
    """E2E tests for ha_config_get_dashboard search mode."""

    async def test_find_card_by_entity(self, mcp_client):
        """Test finding cards by entity_id."""
        logger.info("Starting find_card by entity test")
        mcp = MCPAssertions(mcp_client)

        # Setup: Create dashboard with multiple cards
        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-find-entity",
                "title": "Find Card Test",
                "config": {
                    "views": [
                        {
                            "title": "Test View",
                            "type": "sections",
                            "sections": [
                                {
                                    "title": "Section 1",
                                    "cards": [
                                        {
                                            "type": "tile",
                                            "entity": "sensor.temperature",
                                        },
                                        {"type": "tile", "entity": "sensor.humidity"},
                                    ],
                                }
                            ],
                        }
                    ]
                },
            },
        )

        try:
            # Find card by entity
            result = await mcp.call_tool_success(
                "ha_config_get_dashboard",
                {
                    "url_path": "test-find-entity",
                    "entity_id": "sensor.temperature",
                },
            )
            assert result["success"] is True
            assert result["match_count"] == 1
            assert len(result["matches"]) == 1

            match = result["matches"][0]
            assert match["view_index"] == 0
            assert match["section_index"] == 0
            assert match["card_index"] == 0
            assert "jq_path" in match
            assert match["jq_path"] == ".views[0].sections[0].cards[0]"

            logger.info("find_card by entity test passed")

        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-find-entity"},
            )

    async def test_find_card_by_type(self, mcp_client):
        """Test finding cards by card type."""
        logger.info("Starting find_card by type test")
        mcp = MCPAssertions(mcp_client)

        # Setup
        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-find-type",
                "title": "Find Type Test",
                "config": {
                    "views": [
                        {
                            "cards": [
                                {"type": "tile", "entity": "sensor.temperature"},
                                {"type": "markdown", "content": "Test"},
                                {"type": "tile", "entity": "sensor.humidity"},
                            ]
                        }
                    ]
                },
            },
        )

        try:
            # Find all tile cards
            result = await mcp.call_tool_success(
                "ha_config_get_dashboard",
                {
                    "url_path": "test-find-type",
                    "card_type": "tile",
                },
            )
            assert result["success"] is True
            assert result["match_count"] == 2
            assert len(result["matches"]) == 2
            assert all(m["card_index"] in [0, 2] for m in result["matches"])

            logger.info("find_card by type test passed")

        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-find-type"},
            )

    async def test_find_nested_card_python_path_round_trip(self, mcp_client):
        """find_card → python_transform → re-fetch round trip for a card nested
        under a button-card custom_fields key that contains an apostrophe.

        Pins issue #1599 round-2 items 2/3/5 at the websocket layer: the
        returned ``python_path`` must splice into ``ha_config_set_dashboard``
        and mutate exactly the nested card, even when a key like ``o'brien``
        would break a raw-interpolated locator.
        """
        logger.info("Starting nested-card python_path round-trip test")
        mcp = MCPAssertions(mcp_client)

        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": "test-find-roundtrip",
                "title": "Round Trip Test",
                "config": {
                    "views": [
                        {
                            "cards": [
                                {
                                    "type": "custom:button-card",
                                    "custom_fields": {
                                        # apostrophe key — the #3 regression case
                                        "o'brien": {
                                            "card": {
                                                "type": "tile",
                                                "entity": "sensor.temperature",
                                            }
                                        }
                                    },
                                }
                            ]
                        }
                    ]
                },
            },
        )

        try:
            # 1. Locate the nested tile and capture its python_path + hash.
            found = await mcp.call_tool_success(
                "ha_config_get_dashboard",
                {"url_path": "test-find-roundtrip", "card_type": "tile"},
            )
            assert found["match_count"] == 1
            python_path = found["matches"][0]["python_path"]
            config_hash = found["config_hash"]

            # 2. Splice python_path into a python_transform write.
            update = await mcp.call_tool_success(
                "ha_config_set_dashboard",
                {
                    "url_path": "test-find-roundtrip",
                    "config_hash": config_hash,
                    "python_transform": (
                        f"config{python_path}['name'] = 'Renamed Tile'"
                    ),
                },
            )
            assert update["success"] is True
            assert update["action"] == "python_transform"

            # 3. Re-fetch and confirm exactly the nested card mutated.
            verify = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": "test-find-roundtrip"}
            )
            view_cards = verify["config"]["views"][0]["cards"]
            nested = view_cards[0]["custom_fields"]["o'brien"]["card"]
            assert nested["name"] == "Renamed Tile"
            # Precision: only the nested card mutated. A python_path that resolved
            # to the parent button-card instead would also land a `name`, so pin
            # that the parent is untouched and no card was added/removed.
            assert "name" not in view_cards[0]
            assert len(view_cards) == 1

            logger.info("nested-card python_path round-trip test passed")

        finally:
            await safe_call_tool(
                mcp_client,
                "ha_config_delete_dashboard",
                {"url_path": "test-find-roundtrip"},
            )
