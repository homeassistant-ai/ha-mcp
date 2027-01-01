"""Dashboard edits preserve the reporter's exact data on every existing backend."""

import asyncio
import hashlib
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from ruamel.yaml import YAML

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.exceptions import HomeAssistantCommandError
from ha_mcp.tools.component_api import SERVER_VERSION

from ...utilities.assertions import (
    MCPAssertions,
    assert_mcp_failure,
    assert_mcp_success,
    parse_mcp_result,
    safe_call_tool,
    tool_error_to_result,
)
from ...utilities.topology import component_surface_available

FIXTURES = Path(__file__).with_name("fixtures")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["patch", "python_transform"])
async def test_reporter_dashboard_edits_and_conflicts(  # noqa: PLR0915
    mcp_client, mode, record_property
):
    """Nested template edits and stale hashes work with and without the component."""
    fixture = (FIXTURES / "reporter-media.yaml").read_bytes()
    assert (
        hashlib.sha256(fixture).hexdigest()
        == "2ccc763882e7abe4dd74b4a55bbc293db23e7a647f20696f0e2b23106c160329"
    )
    baseline = YAML(typ="safe").load(fixture)
    section = json.loads((FIXTURES / "reporter-section.json").read_text())
    transform = (FIXTURES / "reporter-transform.txt").read_text()
    path = "native-edit-" + uuid4().hex[:10]
    mcp = MCPAssertions(mcp_client)
    timings = []
    try:
        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": path,
                "title": "E2E Dashboard",
                "config": baseline,
                "MandatoryBPS": False,
            },
        )
        original = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"url_path": path}
        )
        assert len(original["config"]["views"][1]["sections"]) == 3
        if mode == "patch":
            for metadata in (
                {"title": "Must not rename"},
                {"icon": "mdi:home"},
                {"require_admin": False},
                {"show_in_sidebar": False},
            ):
                rejected = await mcp.call_tool_failure(
                    "ha_config_set_dashboard",
                    {
                        "url_path": path,
                        "config_hash": original["config_hash"],
                        "patch": [{"op": "remove", "path": "/views/0"}],
                        "MandatoryBPS": False,
                        **metadata,
                    },
                    expected_error="metadata",
                )
                assert rejected["write_committed"] is False
            untouched = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            assert untouched["config"] == original["config"]
            assert untouched["config_hash"] == original["config_hash"]
            partial = await mcp.call_tool_failure(
                "ha_config_set_dashboard",
                {
                    "url_path": path,
                    "title": "Metadata survives config conflict",
                    "config": baseline,
                    "config_hash": "stale",
                    "MandatoryBPS": False,
                },
                expected_error="conflict",
            )
            assert partial["metadata_updated"] is True
            assert partial["dashboard_created"] is False
            assert partial["write_committed"] is True
            assert partial["config_write_committed"] is False
            registry = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"list_only": True}
            )
            assert (
                next(
                    row["title"]
                    for row in registry["dashboards"]
                    if row["url_path"] == path
                )
                == "Metadata survives config conflict"
            )
        for _ in range(3):
            before = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            arguments = {
                "url_path": path,
                "config_hash": before["config_hash"],
                "MandatoryBPS": False,
            }
            if mode == "patch":
                arguments["patch"] = [
                    {"op": "add", "path": "/views/1/sections/-", "value": section}
                ]
            else:
                arguments["python_transform"] = transform
            started = time.monotonic()
            result = await mcp.call_tool_success("ha_config_set_dashboard", arguments)
            timings.append(time.monotonic() - started)
            assert result["write_committed"] is True
            assert result["post_write_verified"] is True
            after = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            assert after["config"]["views"][1]["sections"] == before["config"]["views"][
                1
            ]["sections"] + [section]
            assert (
                result["config_hash"] == after["config_hash"] != before["config_hash"]
            )
            await mcp.call_tool_failure(
                "ha_config_set_dashboard", arguments, expected_error="conflict"
            )
            unchanged = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            assert unchanged["config_hash"] == after["config_hash"]
            await mcp.call_tool_success(
                "ha_config_set_dashboard",
                {
                    "url_path": path,
                    "config_hash": after["config_hash"],
                    "patch": [{"op": "remove", "path": "/views/1/sections/3"}],
                    "MandatoryBPS": False,
                },
            )
        restored = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"url_path": path}
        )
        assert restored["config"] == original["config"]
        assert restored["config_hash"] == original["config_hash"]
        # The reporter's smallest edit is already present in the supplied fixture.
        noop = await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": path,
                "config_hash": restored["config_hash"],
                "patch": [
                    {
                        "op": "replace",
                        "path": "/views/0/sections/1/cards/0/icon",
                        "value": "mdi:music-box-multiple",
                    }
                ],
                "MandatoryBPS": False,
            },
        )
        assert noop["config_hash"] == restored["config_hash"]
        record_property("dashboard_edit_seconds", json.dumps(timings))
    finally:
        await safe_call_tool(
            mcp_client, "ha_config_delete_dashboard", {"url_path": path}
        )


@pytest.mark.component_topology
@pytest.mark.asyncio
async def test_native_dashboard_backend_measurements(
    mcp_client, ha_client, record_property
):
    """Compare equivalent legacy/native backend work; timing is evidence, not a gate."""
    from ha_mcp.utils.config_hash import compute_config_hash

    try:
        info = await ha_client.run_ws_command({"type": "ha_mcp_tools/info"})
    except HomeAssistantCommandError as refused:
        assert not component_surface_available(), refused
        # Component-absent lanes exercise the public fallback in the test above.
        record_property(
            "dashboard_backend_measurement",
            "component absent; public fallback tested separately",
        )
        return
    # Other HAOS tests can briefly load a server entry. Core retains its shared
    # WS handlers after unload; a component of the server's version serves them.
    assert info["component_version"] == SERVER_VERSION, info

    baseline = YAML(typ="safe").load((FIXTURES / "reporter-media.yaml").read_text())
    path = "edit-bench-" + uuid4().hex[:10]
    mcp = MCPAssertions(mcp_client)
    measurements = {"legacy": [], "native": []}

    async def exchange(message):
        result = await ha_client.run_ws_command(message)
        size = len(json.dumps(message).encode()) + len(json.dumps(result).encode())
        return result, size

    try:
        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": path,
                "title": "E2E Dashboard",
                "config": baseline,
                "MandatoryBPS": False,
            },
        )
        current = await mcp.call_tool_success(
            "ha_config_get_dashboard", {"url_path": path}
        )
        current_hash = current["config_hash"]
        # Alternate order to reduce warm-up/order bias; all edits are actual changes.
        for iteration in range(8):
            for mode in (
                ["legacy", "native"] if iteration % 2 == 0 else ["native", "legacy"]
            ):
                icon = "mdi:lamp" if mode == "legacy" else "mdi:music-box-multiple"
                # Adjacent iterations may begin with the same mode; vary each value.
                icon += "-outline" if iteration % 2 else ""
                started = time.monotonic()
                if mode == "legacy":
                    document, received = await exchange(
                        {"type": "lovelace/config", "url_path": path, "force": True}
                    )
                    assert compute_config_hash(document) == current_hash
                    document["views"][0]["sections"][1]["cards"][0]["icon"] = icon
                    _, saved = await exchange(
                        {
                            "type": "lovelace/config/save",
                            "url_path": path,
                            "config": document,
                        }
                    )
                    verified, reloaded = await exchange(
                        {"type": "lovelace/config", "url_path": path, "force": True}
                    )
                    byte_count, calls = received + saved + reloaded, 3
                    current_hash = compute_config_hash(verified)
                else:
                    result, byte_count = await exchange(
                        {
                            "type": "ha_mcp_tools/dashboard_edit",
                            "url_path": path,
                            "expected_hash": current_hash,
                            "patch": [
                                {
                                    "op": "replace",
                                    "path": "/views/0/sections/1/cards/0/icon",
                                    "value": icon,
                                }
                            ],
                        }
                    )
                    assert result["success"] and result["post_write_verified"], result
                    verified = result["config"]
                    current_hash = result["config_hash"]
                    calls = 1
                assert verified["views"][0]["sections"][1]["cards"][0]["icon"] == icon
                measurements[mode].append(
                    {
                        "seconds": time.monotonic() - started,
                        "bytes": byte_count,
                        "commands": calls,
                    }
                )
        assert max(row["bytes"] for row in measurements["native"]) < min(
            row["bytes"] for row in measurements["legacy"]
        )
        record_property("dashboard_backend_measurements", json.dumps(measurements))
        print("DASHBOARD_BACKEND_MEASUREMENTS " + json.dumps(measurements), flush=True)
    finally:
        await safe_call_tool(
            mcp_client, "ha_config_delete_dashboard", {"url_path": path}
        )


@pytest.mark.component_topology
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["patch", "config"])
async def test_native_concurrent_dashboard_edits_have_one_winner(
    mcp_client, ha_client, mode
):
    """Competing MCP edits exercise Core's real cache/save lifecycle in each topology."""
    try:
        info = await ha_client.run_ws_command({"type": "ha_mcp_tools/info"})
    except HomeAssistantCommandError as refused:
        assert not component_surface_available(), refused
        return
    assert info["component_version"] == SERVER_VERSION, info
    path = "edit-race-" + uuid4().hex[:10]
    mcp = MCPAssertions(mcp_client)
    baseline = {"views": [{"title": "Before", "cards": []}]}

    async def edit(title, config_hash):
        params = {
            "url_path": path,
            "config_hash": config_hash,
            "MandatoryBPS": False,
        }
        if mode == "patch":
            params["patch"] = [
                {"op": "replace", "path": "/views/0/title", "value": title}
            ]
        else:
            params["config"] = {"views": [{"title": title, "cards": []}]}
        try:
            raw = await mcp_client.call_tool("ha_config_set_dashboard", params)
            return parse_mcp_result(raw)
        except ToolError as exc:
            return tool_error_to_result(exc)

    try:
        await mcp.call_tool_success(
            "ha_config_set_dashboard",
            {
                "url_path": path,
                "title": "E2E Dashboard",
                "config": baseline,
                "MandatoryBPS": False,
            },
        )
        for attempt in range(3):
            before = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            titles = [f"Writer A {attempt}", f"Writer B {attempt}"]
            results = await asyncio.gather(
                *(edit(title, before["config_hash"]) for title in titles)
            )
            winners = [
                i for i, result in enumerate(results) if result.get("success") is True
            ]
            assert len(winners) == 1, results
            winner = winners[0]
            saved = assert_mcp_success(results[winner])
            rejected = assert_mcp_failure(
                results[1 - winner], expected_error="conflict"
            )
            assert saved["write_committed"] is True
            assert saved["post_write_verified"] is True
            assert rejected["reason"] == "conflict"
            assert rejected["write_committed"] is False
            after = await mcp.call_tool_success(
                "ha_config_get_dashboard", {"url_path": path}
            )
            assert after["config"] == {
                "views": [{"title": titles[winner], "cards": []}]
            }
            assert after["config_hash"] == saved["config_hash"] != before["config_hash"]
        if mode == "config":
            await _edit_two_views_at_once(mcp_client, path, after["config_hash"])
    finally:
        await safe_call_tool(
            mcp_client, "ha_config_delete_dashboard", {"url_path": path}
        )


async def _edit_two_views_at_once(mcp_client, path, config_hash):
    """Edits of different views, from the same read, both land; Core older than
    2027.1 has no such edit and says so."""
    mcp = MCPAssertions(mcp_client)
    write = {"url_path": path, "MandatoryBPS": False}
    views = [{"title": "Left", "cards": []}, {"title": "Right", "cards": []}]
    await mcp.call_tool_success(
        "ha_config_set_dashboard",
        {**write, "config_hash": config_hash, "config": {"views": views}},
    )
    try:
        raw = await mcp_client.call_tool(
            "ha_config_get_dashboard", {"url_path": path, "view_index": 0}
        )
    except ToolError as exc:
        assert "2027.1" in str(exc)
        refused = await mcp.call_tool_failure(
            "ha_config_set_dashboard",
            {**write, "view_action": "save", "config": views[0]},
        )
        assert refused["reason"] == "view_tools_missing"
        return
    read = parse_mcp_result(raw)
    await asyncio.gather(
        *(
            mcp.call_tool_success(
                "ha_config_set_dashboard",
                {
                    **write,
                    "view_index": view["index"],
                    "config_version": view["config_version"],
                    "python_transform": "config['title'] += ' edited'",
                },
            )
            for view in read["views"]
        )
    )
    after = await mcp.call_tool_success("ha_config_get_dashboard", {"url_path": path})
    assert [view["title"] for view in after["config"]["views"]] == [
        "Left edited",
        "Right edited",
    ]
