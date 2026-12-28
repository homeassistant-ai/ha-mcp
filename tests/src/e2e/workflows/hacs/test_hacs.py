"""
Marketplace E2E tests for ``ha_get_hacs_info`` and ``ha_manage_hacs``.

Home Assistant 2026.11 replaced HACS with its built-in Marketplace; the tools
keep their HACS names and drive Core's ``marketplace/*`` WebSocket API. The
test environment's seeded store entry is the Marketplace's.

Every test here is answered from the seeded store, with no call to GitHub.
What reaches GitHub (an install, a refresh, a custom repository, a version or
beta change) is tested in the unit tests, where Core's ``aioclient_mock``
answers for GitHub.
"""

import logging

import pytest

from ha_mcp._vendor.fastmcp.exceptions import ToolError

from ...utilities.assertions import (
    MCPAssertions,
    parse_mcp_result,
    tool_error_to_result,
)
from ...utilities.topology import component_surface_available
from ...utilities.wait_helpers import wait_for_tool_result

logger = logging.getLogger(__name__)

# The Marketplace's own name for what HA-MCP also accepts as "lovelace".
_NATIVE_CATEGORY = {"lovelace": "plugin"}

# The seed's critical row, already acknowledged.
_SEED_CRITICAL = "test/test"


def extract_store_data(raw_result) -> dict:
    """The tool's ``data`` with its top-level ``success`` and ``warnings``."""
    parsed = parse_mcp_result(raw_result)
    if isinstance(parsed, dict) and isinstance(parsed.get("data"), dict):
        data = dict(parsed["data"])
        data["success"] = parsed.get("success")
        if "warnings" in parsed:
            data["warnings"] = parsed["warnings"]
        return data
    return parsed


async def store_call(mcp_client, tool_name: str, params: dict) -> dict:
    """Call a store tool; a ToolError comes back as its structured body."""
    try:
        return extract_store_data(await mcp_client.call_tool(tool_name, params))
    except ToolError as exc:
        return tool_error_to_result(exc)


async def search(mcp_client, **params) -> dict:
    data = await store_call(
        mcp_client, "ha_get_hacs_info", {"action": "search", **params}
    )
    assert data.get("success"), f"Marketplace search failed: {data.get('error')}"
    return data


async def accept_warning(mcp_client) -> None:
    """Accept the first-run warning for the server's own user (per user in Core)."""
    async with MCPAssertions(mcp_client) as mcp:
        await mcp.call_tool_success(
            "ha_manage_hacs", {"action": "accept_warning", "confirm": True}
        )


def _download_source(read: dict) -> tuple[list, object]:
    """The sources and the one shown as saved, from the form
    ``download_source`` returns: Core's formatted ``fields`` with the
    component, its REST ``data_schema`` (the shown value under
    ``description``) without."""
    step = read["data"]["flow_preview"]
    fields = step["fields"] if "fields" in step else step["data_schema"]
    field = next(f for f in fields if f["name"] == "profile")
    if "suggested_value" in field:
        shown = field["suggested_value"]
    else:
        shown = field["description"]["suggested_value"]
    return field["selector"]["select"]["options"], shown


def critical_rows(data: dict) -> dict[str, dict]:
    return {row["repository"]: row for row in data["data"]["results"]}


@pytest.mark.hacs
class TestSearch:
    async def test_list_installed(self, mcp_client):
        data = await search(mcp_client, installed_only=True, max_results=100)

        assert data["installed_only"] is True
        assert data["category_filter"] is None
        assert all(repo["installed"] for repo in data["results"])
        assert data["count"] == len(data["results"])
        assert "api" not in data["store"]
        assert "categories" in data["store"]

    @pytest.mark.parametrize("category", ["integration", "lovelace", "theme"])
    async def test_a_category_returns_only_its_rows(self, mcp_client, category):
        data = await search(mcp_client, category=category, max_results=20)

        assert data["category_filter"] == category
        native = _NATIVE_CATEGORY.get(category, category)
        assert data["results"], data
        assert all(repo["category"] == native for repo in data["results"])

    async def test_a_query_returns_the_stores_rows_in_pages(self, mcp_client):
        data = await search(mcp_client, query="mushroom card", max_results=5)

        assert data["query"] == "mushroom card"
        assert data["results"], data
        assert data["count"] == len(data["results"]) <= 5
        assert data["has_more"] == (data["total_matches"] > data["count"])
        # The rows are the store's own: HA-MCP adds no relevance score.
        assert all("score" not in repo for repo in data["results"])

    async def test_a_query_nothing_matches_is_an_empty_page(self, mcp_client):
        data = await search(mcp_client, query="xyznonexistent12345abcdef")

        assert data["total_matches"] == 0
        assert data["results"] == []
        assert data["has_more"] is False


@pytest.mark.hacs
class TestReads:
    async def test_an_unknown_name_is_not_found(self, mcp_client):
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_get_hacs_info",
                {"action": "info", "repository_id": "nonexistent/repo12345"},
            )
        assert data["error"]["code"] == "RESOURCE_NOT_FOUND", data

    async def test_an_unknown_id_keeps_cores_code(self, mcp_client):
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_get_hacs_info", {"action": "info", "repository_id": "999999999"}
            )
        assert data["error"]["code"] == "RESOURCE_NOT_FOUND", data
        assert data["ha_error_code"] == "repository_not_found", data

    async def test_removed_and_critical_lists(self, mcp_client):
        async with MCPAssertions(mcp_client) as mcp:
            removed = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "removed", "max_results": 5}
            )
            critical = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "critical"}
            )

        assert removed["data"]["count"] <= 5
        assert critical["data"]["count"] == len(critical["data"]["results"])
        assert critical_rows(critical)[_SEED_CRITICAL]["acknowledged"] is True

    async def test_the_download_source_form_names_cores_sources(self, mcp_client):
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "download_source"}
            )

        options, shown = _download_source(data)
        assert "default" in options, data
        assert shown in options, data


@pytest.mark.hacs
class TestEntryFlows:
    """Each flow is opened and ended unchanged: its next step would contact
    GitHub or switch the download source."""

    @pytest.mark.parametrize("action", ["connect_github", "set_download_source"])
    async def test_a_flow_opens_and_ends_on_abort(self, mcp_client, action):
        async with MCPAssertions(mcp_client) as mcp:
            opened = await mcp.call_tool_success("ha_manage_hacs", {"action": action})
            ended = await mcp.call_tool_success(
                "ha_manage_hacs",
                {"action": action, "flow_id": opened["data"]["flow_id"], "abort": True},
            )

        assert ended["data"]["aborted"] is True, ended


@pytest.mark.hacs
@pytest.mark.slow
class TestWrites:
    async def test_an_install_waits_for_the_warning_of_the_servers_user(
        self, mcp_client
    ):
        """Core keeps the first-run warning per user: the refusal names the
        confirmed accept action, which accepts it for the server's own user
        (Supervisor's on the in-app lane, which nobody can log in as)."""
        found = await search(mcp_client, max_results=1)
        # Core has no command to take an acceptance back.
        if found["store"]["warning_accepted"]:
            pytest.skip("The server's user already accepted the Marketplace warning")
        assert found["results"], found
        async with MCPAssertions(mcp_client) as mcp:
            refused = await mcp.call_tool_failure(
                "ha_manage_hacs",
                {"action": "download", "repository_id": str(found["results"][0]["id"])},
            )
            assert refused["ha_error_code"] == "warning_not_accepted", refused
            assert "accept_warning" in str(refused), refused
        await accept_warning(mcp_client)
        readback = await search(mcp_client, max_results=1)
        assert readback["store"]["warning_accepted"] is True

    async def test_a_repository_never_installed_is_cores_refusal(self, mcp_client):
        found = await search(mcp_client, query="mushroom", max_results=5)
        target = next((r for r in found["results"] if not r["installed"]), None)
        if target is None:
            pytest.skip("No repository that is not installed")
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_manage_hacs", {"action": "remove", "repository_id": target["id"]}
            )
        assert data["ha_error_code"] == "repository_not_installed", data

    @pytest.mark.parametrize("action", ["download", "remove"])
    async def test_an_unknown_name_is_not_found(self, mcp_client, action):
        async with MCPAssertions(mcp_client) as mcp:
            data = await mcp.call_tool_failure(
                "ha_manage_hacs",
                {"action": action, "repository_id": "nonexistent/fake-repo-12345"},
            )
        assert data["error"]["code"] == "RESOURCE_NOT_FOUND", data

    async def test_acknowledging_a_critical_repository_keeps_it_acknowledged(
        self, mcp_client
    ):
        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_success(
                "ha_manage_hacs",
                {"action": "acknowledge_critical", "repository": _SEED_CRITICAL},
            )
            critical = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "critical"}
            )

        assert critical_rows(critical)[_SEED_CRITICAL]["acknowledged"] is True

    async def test_saving_the_download_source_in_use_keeps_it(self, mcp_client):
        """Only the source the read shows as current is saved: another one
        would switch where the session's later installs come from."""

        async with MCPAssertions(mcp_client) as mcp:
            before = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "download_source"}
            )
            _, current = _download_source(before)
            await mcp.call_tool_success(
                "ha_manage_hacs",
                {"action": "set_download_source", "config": {"profile": current}},
            )
            if not component_surface_available():
                # Saving reloads the Marketplace; without the component the
                # tool returns before that reload ends, and the store answers
                # again once it is loaded.
                await wait_for_tool_result(
                    mcp_client,
                    "ha_get_hacs_info",
                    {"action": "search", "max_results": 1},
                    lambda data: True,
                    timeout=60,
                    description="the Marketplace after its reload",
                )
            after = await mcp.call_tool_success(
                "ha_get_hacs_info", {"action": "download_source"}
            )

        assert _download_source(after)[1] == current, after

    async def test_clear_new_clears_the_flag(self, mcp_client):
        found = await search(mcp_client, status=["new"], max_results=1)
        if not found["results"]:
            pytest.skip("No repository is new")
        repo_id = str(found["results"][0]["id"])
        async with MCPAssertions(mcp_client) as mcp:
            await mcp.call_tool_success(
                "ha_manage_hacs", {"action": "clear_new", "repository_id": repo_id}
            )
        after = await search(mcp_client, status=["new"], max_results=100)
        assert repo_id not in {str(r["id"]) for r in after["results"]}
