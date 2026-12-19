"""``ha_get_overview`` repairs: dismissed ones filtered, Core's rows passed on.

Regression coverage for issue #1307: dismissed repairs are filtered by default
(matching the Home Assistant Repairs UI), and each repair is Core's own row,
with the Repairs page text when the component is installed. The issues
are raised and ignored through Core's issue registry and read back by the tool
over the server's own client.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import (
    HomeAssistantClient,
    HomeAssistantConnectionError,
)
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.smart_search import SmartSearchTools
from ha_mcp.tools.tools_search import SearchTools

from ._component_frames import older_component
from ._tool_errors import error_of


def _tools(client: HomeAssistantClient) -> SearchTools:
    return SearchTools(client, SmartSearchTools(client=client))


@pytest.fixture
async def repairs(hass: HomeAssistant, core_client: HomeAssistantClient) -> None:
    """Load the integrations that answer the overview's reads."""
    assert await async_setup_component(hass, "config", {})
    assert await async_setup_component(hass, "repairs", {})
    assert await async_setup_component(hass, "persistent_notification", {})


def _raise(
    hass: HomeAssistant,
    issue_id: str,
    *,
    ignored: bool = False,
    fixable: bool = True,
) -> None:
    ir.async_create_issue(
        hass,
        "demo",
        issue_id,
        is_fixable=fixable,
        severity=ir.IssueSeverity.WARNING,
        translation_key="demo_issue",
    )
    if ignored:
        ir.async_ignore_issue(hass, "demo", issue_id, True)


async def _overview(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    return await _tools(client).ha_get_overview(detail_level="minimal", **kwargs)


def _ids(result: dict[str, Any]) -> set[str]:
    return {repair["issue_id"] for repair in result["repairs"]}


async def test_dismissed_repairs_are_left_out_and_counted_apart(
    hass: HomeAssistant, core_client: HomeAssistantClient, repairs: None
) -> None:
    """By default only active repairs are listed and counted; the dismissed
    ones are reported as a separate count so an agent can opt in."""
    _raise(hass, "active_one")
    _raise(hass, "active_unfixable", fixable=False)
    _raise(hass, "dismissed_one", ignored=True)
    _raise(hass, "dismissed_two", ignored=True, fixable=False)

    result = await _overview(core_client)

    assert result["repair_count"] == 2
    assert _ids(result) == {"active_one", "active_unfixable"}
    assert result["dismissed_repair_count"] == 2


async def test_include_dismissed_lists_every_repair_without_separate_count(
    hass: HomeAssistant, core_client: HomeAssistantClient, repairs: None
) -> None:
    _raise(hass, "active_one")
    _raise(hass, "dismissed_one", ignored=True)

    result = await _overview(core_client, include_dismissed_repairs=True)

    assert result["repair_count"] == 2
    assert "dismissed_repair_count" not in result
    assert _ids(result) == {"active_one", "dismissed_one"}


async def _raise_with_cores_strings(
    hass: HomeAssistant, client: HomeAssistantClient, tmp_path: Path
) -> dict[str, Any]:
    """A repair Core has a title and description for, as Core lists it. The
    development-repo path keeps the frontend, which serves the strings, off its
    package files."""
    config = {"frontend": {"development_repo": str(tmp_path)}}
    assert await async_setup_component(hass, "frontend", config)
    ir.async_create_issue(
        hass,
        "homeassistant",
        "deprecated_yaml_probe",
        is_fixable=False,
        learn_more_url="https://example.com",
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_yaml",
        translation_placeholders={"domain": "probe", "integration_title": "Probe"},
    )
    listed = await client.send_websocket_message({"type": "repairs/list_issues"})
    (core_row,) = listed["result"]["issues"]
    return core_row


async def test_each_repair_is_cores_row_with_the_repairs_page_text(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    repairs: None,
    tmp_path: Path,
) -> None:
    """With the component, Core's ``repairs/list_issues`` row passes through
    whole, with the title and description the Repairs page shows."""
    core_row = await _raise_with_cores_strings(hass, component_core_client, tmp_path)

    (repair,) = (await _overview(component_core_client))["repairs"]

    assert repair.items() >= core_row.items()
    assert "Probe" in repair["title"]
    assert "Probe" in repair["description"]


@pytest.mark.parametrize(
    "fields", [None, ["repairs"]], ids=["whole-overview", "repairs-only"]
)
async def test_without_the_component_repairs_are_cores_rows_without_text(
    hass: HomeAssistant,
    core_client: HomeAssistantClient,
    repairs: None,
    tmp_path: Path,
    fields: list[str] | None,
) -> None:
    """The route without the component is frozen: it passes Core's row on
    without the Repairs page text, even where Core has it, and says that the
    text needs the component."""
    core_row = await _raise_with_cores_strings(hass, core_client, tmp_path)

    result = await _overview(core_client, fields=fields)

    assert result["repairs"] == [core_row]
    assert any(
        "repairs carry no title or description" in warning
        and COMPONENT_INSTALL_HINT in warning
        for warning in result["warnings"]
    )


@pytest.mark.parametrize(
    "fields", [None, ["repairs"]], ids=["whole-overview", "repairs-only"]
)
async def test_repairs_through_an_outdated_component_say_to_update_it(
    component_core_client: HomeAssistantClient,
    repairs: None,
    monkeypatch: pytest.MonkeyPatch,
    fields: list[str] | None,
) -> None:
    """An outdated component is the tool's error, also when only the repairs
    are asked for."""
    older_component(monkeypatch, "overview_effective_area")

    with pytest.raises(ToolError) as exc_info:
        await _overview(component_core_client, fields=fields)

    assert error_of(exc_info)["code"] == "COMPONENT_OUTDATED"


@pytest.mark.legacy_component_fallback
async def test_repairs_through_an_outdated_component_with_the_fallback_say_to_update_it(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    repairs: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the legacy fallback the overview answers, and the repairs' missing
    text points to the update, not to an install."""
    older_component(monkeypatch, "overview_effective_area")
    _raise(hass, "active_one")

    result = await _overview(component_core_client, fields=["repairs"])

    (repair,) = result["repairs"]
    assert "title" not in repair
    assert any(
        "repairs carry no title or description" in warning and "Update it" in warning
        for warning in result["warnings"]
    )


async def test_repairs_without_cores_strings_say_why_they_carry_no_title(
    hass: HomeAssistant, component_core_client: HomeAssistantClient, repairs: None
) -> None:
    _raise(hass, "active_one")

    result = await _overview(component_core_client)

    (repair,) = result["repairs"]
    assert "title" not in repair
    assert any("repair strings" in w for w in result["warnings"])


async def test_no_repairs_yields_zero_count_and_empty_list(
    core_client: HomeAssistantClient, repairs: None
) -> None:
    """``repairs`` is always present, so ``fields=["repairs"]`` never trips
    the projection's unknown-key warning on a clean instance."""
    result = await _overview(core_client)

    assert result["repair_count"] == 0
    assert result["repairs"] == []
    assert "dismissed_repair_count" not in result
    assert "warnings" not in result


async def test_only_dismissed_repairs_report_none_active(
    hass: HomeAssistant, core_client: HomeAssistantClient, repairs: None
) -> None:
    for i in range(3):
        _raise(hass, f"dismissed_{i}", ignored=True)

    result = await _overview(core_client)

    assert result["repair_count"] == 0
    assert result["repairs"] == []
    assert result["dismissed_repair_count"] == 3


async def test_unanswered_repairs_read_keeps_overview_with_error(
    hass: HomeAssistant, core_client: HomeAssistantClient, repairs: None
) -> None:
    """With no WebSocket answer the overview still returns, with
    ``repairs_error`` naming the failure and an empty ``repairs`` list."""
    _raise(hass, "active_one")

    with patch.object(
        core_client,
        "send_websocket_message",
        side_effect=HomeAssistantConnectionError("ws disconnect"),
    ):
        result = await _overview(core_client)

    assert result["repair_count"] == 0
    assert result["repairs"] == []
    assert "ws disconnect" in result["repairs_error"]


async def test_rejected_repairs_read_surfaces_core_error(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    """Without the repairs integration Core rejects ``repairs/list_issues``;
    the overview says so instead of reporting zero repairs as if clean."""
    assert await async_setup_component(hass, "config", {})

    result = await _overview(core_client)

    assert result["repair_count"] == 0
    assert result["repairs"] == []
    assert "Unknown command" in result["repairs_error"]
