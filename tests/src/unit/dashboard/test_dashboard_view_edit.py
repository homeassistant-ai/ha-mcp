"""One dashboard view read and edited on its own version, through Core's tools.

Core has these tools since 2027.1. The tests marked ``CORE_HAS_VIEW_TOOLS`` run
on such a Core only; on an older one the edit names the version it needs.
"""

from __future__ import annotations

from importlib.util import find_spec
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component
from homeassistant.util.file import WriteError

from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.config import get_global_settings
from ha_mcp.tools.tools_config_dashboards import DashboardConfigTools
from ha_mcp.utils.config_hash import compute_config_hash

from .._tool_errors import rejected_call_body
from ._dashboard_edit_routing_core import (
    SAVE,
    URL,
    advice,
    failing,
    live_dashboard,
    lovelace,
    refused,
    set_dashboard,
    stored,
    use_backend,
)

HOME: dict[str, Any] = {"title": "Home", "cards": []}
OFFICE: dict[str, Any] = {"title": "Office", "cards": []}
LAB: dict[str, Any] = {"title": "Lab", "cards": []}
TWO_VIEWS: dict[str, Any] = {"title": "Mine", "views": [HOME, OFFICE]}

_SERVED = find_spec("homeassistant.components.lovelace.llm") is not None
CORE_HAS_VIEW_TOOLS = pytest.mark.skipif(
    not _SERVED, reason="this Core has no tools for one dashboard view"
)


@pytest.fixture
async def client(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> HomeAssistantClient:
    """The component on a ``hass`` whose ``test-dashboard`` has two views."""
    use_backend(hass, monkeypatch, "native")
    assert await async_setup_component(hass, "llm", {})
    await lovelace(hass, core_client, TWO_VIEWS)
    return core_client


async def read_view(
    client: HomeAssistantClient, index: int, url_path: str | None = URL, **kwargs: Any
) -> dict[str, Any]:
    result: dict[str, Any] = await DashboardConfigTools(client).ha_config_get_dashboard(
        url_path=url_path, view_index=index, **kwargs
    )
    return result


async def version_of(client: HomeAssistantClient, index: int) -> str:
    version: str = (await read_view(client, index))["views"][index]["config_version"]
    return version


async def save_by_another(
    client: HomeAssistantClient, *views: dict[str, Any], **config: Any
) -> None:
    await client.run_ws_command(
        {"type": SAVE, "url_path": URL, "config": {**config, "views": list(views)}}
    )


@CORE_HAS_VIEW_TOOLS
async def test_a_view_read_has_every_version_and_one_config(
    client: HomeAssistantClient,
) -> None:
    result = await read_view(client, 1)

    assert (result["success"], result["action"]) == (True, "get")
    assert result["view_config"] == OFFICE
    assert [view["title"] for view in result["views"]] == ["Home", "Office"]
    versions = [view["config_version"] for view in result["views"]]
    assert len(set(versions)) == 2


@CORE_HAS_VIEW_TOOLS
async def test_a_view_is_read_by_the_dashboards_internal_id(
    client: HomeAssistantClient,
) -> None:
    internal_id = URL.replace("-", "_")

    result = await read_view(client, 1, internal_id)

    assert result["view_config"] == OFFICE
    assert (result["url_path"], result["resolved_from"]) == (URL, internal_id)


@CORE_HAS_VIEW_TOOLS
async def test_a_view_read_says_it_does_not_reload_the_dashboard(
    client: HomeAssistantClient,
) -> None:
    result = await read_view(client, 1, force_reload=True)

    assert "force_reload ignored" in " ".join(result["warnings"])
    assert "warnings" not in await read_view(client, 1)


@pytest.mark.parametrize("mode", [{"list_only": True}, {"query": "Office"}])
async def test_a_list_or_search_says_it_reads_no_view(
    client: HomeAssistantClient, mode: dict[str, Any]
) -> None:
    result = await DashboardConfigTools(client).ha_config_get_dashboard(
        view_index=1, **mode
    )

    assert "view_index ignored" in " ".join(result["warnings"])


@CORE_HAS_VIEW_TOOLS
@pytest.mark.parametrize(
    "edit",
    [
        {"config": LAB},
        {"python_transform": "config['title'] = 'Lab'"},
        {"config": LAB, "view_action": "save"},
    ],
)
async def test_a_change_to_another_view_does_not_block_an_edit(
    client: HomeAssistantClient, edit: dict[str, Any]
) -> None:
    version = await version_of(client, 1)
    changed = {**HOME, "title": "Changed meanwhile"}
    await save_by_another(client, changed, OFFICE, title="Mine")

    result = await set_dashboard(client, view_index=1, config_version=version, **edit)

    saved = {"title": "Mine", "views": [changed, LAB]}
    assert await stored(client) == saved
    assert (result["action"], result["saved_view"]) == ("save_view", 1)
    assert result["write_committed"] is result["post_write_verified"] is True
    assert result["config_hash"] == compute_config_hash(saved)
    assert len(result["render_paths"]) == 2
    assert result["views"][1]["config_version"] == await version_of(client, 1)


@CORE_HAS_VIEW_TOOLS
@pytest.mark.parametrize(
    "edit",
    [
        {"config": LAB},
        {"python_transform": "del config['no_such_key']"},
        {"view_action": "delete"},
    ],
)
async def test_an_edit_of_a_view_changed_since_the_read_is_refused(
    client: HomeAssistantClient, edit: dict[str, Any]
) -> None:
    version = await version_of(client, 1)
    current = {"views": [HOME, {**OFFICE, "title": "Changed meanwhile"}]}
    await save_by_another(client, *current["views"])

    body = await refused(client, view_index=1, config_version=version, **edit)

    assert "View 1" in body["error"]["message"]
    assert body["write_committed"] is False
    assert "view_index" in advice(body)
    assert await stored(client) == current


@CORE_HAS_VIEW_TOOLS
async def test_a_view_is_added_then_deleted_with_the_version_the_reply_gave(
    client: HomeAssistantClient,
) -> None:
    added = await set_dashboard(client, view_action="save", config=LAB)
    assert added["saved_view"] == 2
    assert (await stored(client))["views"] == [HOME, OFFICE, LAB]

    deleted = await set_dashboard(
        client,
        view_action="delete",
        view_index=0,
        config_version=added["views"][0]["config_version"],
    )

    assert deleted["action"] == "delete_view"
    assert [view["title"] for view in deleted["views"]] == ["Office", "Lab"]
    assert (await stored(client))["views"] == [OFFICE, LAB]


@CORE_HAS_VIEW_TOOLS
async def test_cores_refusal_of_a_dashboard_without_editable_views_is_passed_on(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    generated = {"strategy": {"type": "original-states"}}
    await client.run_ws_command({"type": SAVE, "url_path": URL, "config": generated})

    strategy = await refused(client, view_action="save", config=LAB)
    built_in = await refused(client, "default", view_action="save", config=LAB)

    assert "strategy" in strategy["error"]["message"]
    assert "'lovelace'" in built_in["error"]["message"]
    for body in (strategy, built_in):
        assert (body["reason"], body["write_committed"]) == ("core_refused", False)
        assert "config_hash" in advice(body)
    assert await stored(client) == generated


@CORE_HAS_VIEW_TOOLS
async def test_a_view_shown_but_not_written_to_disk_is_not_reported_as_refused(
    hass: HomeAssistant, client: HomeAssistantClient
) -> None:
    """Core replaces the loaded config first, then raises when the disk fails."""
    dashboard = live_dashboard(hass)
    real = dashboard.async_save

    async def disk_full(config: dict[str, Any]) -> None:
        await real(config)
        raise WriteError("disk full")

    with patch.object(dashboard, "async_save", side_effect=disk_full):
        body = await refused(client, view_action="save", config=LAB)

    assert body["reason"] == "write_outcome_unknown"
    assert body["write_committed"] is None
    assert "disk full" in body["error"]["message"]


@CORE_HAS_VIEW_TOOLS
async def test_a_view_edit_core_cannot_read_back_says_so_and_checks_the_saved_view(
    hass: HomeAssistant, client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core saved the view; when the dashboard cannot be read back, no render
    paths are claimed for a config nobody read."""
    monkeypatch.setattr(get_global_settings(), "dashboard_card_check", False)
    view = {**LAB, "cards": [{"type": "tile"}]}

    with failing(hass, "async_load", from_call=2):
        result = await set_dashboard(
            client, view_action="save", config=view, card_check_hold_minutes=0
        )

    assert (result["write_committed"], result["post_write_verified"]) == (True, False)
    assert result["config_hash"] is None
    assert "render_paths" not in result
    said = " ".join(result["warnings"])
    assert "could not be verified" in said
    assert "turned off in the HA-MCP settings" in said
    assert (await stored(client))["views"] == [HOME, OFFICE, view]


@pytest.mark.skipif(_SERVED, reason="this Core has the tools")
async def test_an_older_core_says_which_version_a_view_edit_needs(
    client: HomeAssistantClient,
) -> None:
    """Delete once 2027.1 is released."""
    saved = await refused(client, view_action="save", config=LAB)
    read = await rejected_call_body(read_view(client, 0))

    assert saved["reason"] == "view_tools_missing"
    assert saved["write_committed"] is False
    for body in (saved, read):
        assert "2027.1" in advice(body)
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
@pytest.mark.parametrize(
    ("edit", "named"),
    [
        ({"view_index": 0, "config": LAB}, "config_version"),
        ({"view_index": 0, "python_transform": "config['a'] = 1"}, "config_version"),
        ({"view_action": "save", "python_transform": "config['a'] = 1"}, "view_config"),
        (
            {"view_action": "save", "patch": [{"op": "remove", "path": "/a"}]},
            "view_config",
        ),
    ],
)
async def test_what_a_view_edit_lacks_is_refused_by_core_and_writes_nothing(
    client: HomeAssistantClient, edit: dict[str, Any], named: str
) -> None:
    """Core names its own arguments; the advice names the tool's for them."""
    body = await refused(client, **edit)

    assert body["reason"] == "core_refused"
    assert named in body["error"]["message"]
    assert "python_transform with a view_index" in advice(body)
    assert "takes no patch" in advice(body)
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
async def test_a_version_without_its_view_index_adds_no_view(
    client: HomeAssistantClient,
) -> None:
    """Core adds a view when it gets no index, and then compares no version:
    the edited copy of a view would land beside the view it was read from."""
    version = await version_of(client, 1)

    body = await refused(client, config_version=version, config=LAB)

    assert (body["reason"], body["write_committed"]) == ("view_index_needed", False)
    assert "view_index" in body["error"]["message"]
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
async def test_a_transform_of_a_view_that_is_not_there_is_the_edits_refusal(
    client: HomeAssistantClient,
) -> None:
    body = await refused(
        client, view_index=9, config_version="any", python_transform="config['a'] = 1"
    )

    assert (body["reason"], body["action"]) == ("view_not_read", "save_view")
    assert body["write_committed"] is False
    assert "no view with index 9" in body["error"]["message"]
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
async def test_a_view_that_is_not_there_is_not_read(
    client: HomeAssistantClient,
) -> None:
    body = await rejected_call_body(read_view(client, 9))

    assert body["error"]["code"] == "RESOURCE_NOT_FOUND"
    assert "no view with index 9" in body["error"]["message"]


@CORE_HAS_VIEW_TOOLS
@pytest.mark.parametrize("url_path", [None, "default"])
async def test_a_view_of_the_default_dashboard_is_read_under_cores_name_for_it(
    client: HomeAssistantClient, url_path: str | None
) -> None:
    result = await read_view(client, 0, url_path)

    assert (result["url_path"], result["configured"]) == ("lovelace", False)


@CORE_HAS_VIEW_TOOLS
@pytest.mark.parametrize(
    "edit",
    [
        {"config": {**LAB, "sections": [{"cards": {"item": []}}]}},
        {"python_transform": "config['sections'] = [{'cards': {'item': []}}]"},
    ],
)
async def test_section_cards_that_are_no_list_are_not_saved_in_a_view(
    client: HomeAssistantClient, edit: dict[str, Any]
) -> None:
    """Core checks a view's own lists only; the frontend breaks on this one."""
    version = await version_of(client, 1)

    body = await refused(client, view_index=1, config_version=version, **edit)

    assert "view.sections[0].cards" in body["malformed_list_fields"]
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
async def test_a_view_edit_says_when_the_card_check_is_turned_off(
    client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A view edit sends the card check's settings with the save, as a save of
    the whole dashboard does."""
    monkeypatch.setattr(get_global_settings(), "dashboard_card_check", False)
    view = {**LAB, "cards": [{"type": "tile"}]}

    result = await set_dashboard(
        client, view_action="save", config=view, card_check_hold_minutes=0
    )

    assert "turned off in the HA-MCP settings" in " ".join(result["warnings"])
    assert (await stored(client))["views"] == [HOME, OFFICE, view]


@CORE_HAS_VIEW_TOOLS
async def test_a_card_searchs_path_in_a_view_transform_says_what_to_leave_out(
    client: HomeAssistantClient,
) -> None:
    """A card search's python_path starts at the dashboard, a view edit's
    ``config`` at the view."""
    version = await version_of(client, 1)

    body = await refused(
        client,
        view_index=1,
        config_version=version,
        python_transform="config['views'][1]['title'] = 'Lab'",
    )

    assert "leave ['views'][1] out" in advice(body)
    assert await stored(client) == TWO_VIEWS


@CORE_HAS_VIEW_TOOLS
async def test_a_view_edit_names_the_parameters_it_did_not_use(
    client: HomeAssistantClient,
) -> None:
    version = await version_of(client, 1)

    result = await set_dashboard(
        client, view_index=1, config_version=version, config=LAB, title="New"
    )

    assert "title ignored" in " ".join(result["warnings"])
    assert (await stored(client))["views"] == [HOME, LAB]
    clean = await set_dashboard(client, view_action="save", config=LAB)
    assert "ignored" not in " ".join(clean.get("warnings", []))


@CORE_HAS_VIEW_TOOLS
async def test_a_deleted_view_does_not_report_a_transform_it_never_ran(
    client: HomeAssistantClient,
) -> None:
    version = await version_of(client, 0)

    result = await set_dashboard(
        client,
        view_action="delete",
        view_index=0,
        config_version=version,
        python_transform="config['title'] = 'Never'",
    )

    assert "python_transform ignored" in " ".join(result["warnings"])
    assert "python_expression" not in result
    assert (await stored(client))["views"] == [OFFICE]


async def test_without_the_component_a_view_edit_says_it_needs_it(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await lovelace(hass, core_client, TWO_VIEWS)

    saved = await refused(core_client, view_action="save", config=LAB)
    read = await rejected_call_body(read_view(core_client, 0))

    for body in (saved, read):
        assert body["error"]["code"] == "COMPONENT_NOT_INSTALLED"
    assert await stored(core_client) == TWO_VIEWS
