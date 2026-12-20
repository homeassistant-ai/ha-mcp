"""``ha_get_system_health``'s repairs: Core's own answer, with Core's data.

With the component the repairs are Core's ``repairs__get_issues`` answer;
without it, Core's ``repairs/list_issues`` rows and a warning that they carry
no texts. The issues are created in Core's issue registry, so every reply is
Core's own.
"""

import re
from typing import Any

import pytest
from homeassistant.auth.models import User
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, MockModule, mock_integration

from ha_mcp._vendor.fastmcp.exceptions import ToolError
from ha_mcp.client.rest_client import HomeAssistantClient
from ha_mcp.tools import component_api
from ha_mcp.tools.component_advice import COMPONENT_INSTALL_HINT
from ha_mcp.tools.tools_system import SystemTools
from ha_mcp.tools.util_helpers import core_repairs

from ._component_frames import older_component
from ._repairs_tool_core import cores_issues
from ._repairs_tool_core import either_route as either_route
from ._tool_errors import error_body

_UNFILLED_PLACEHOLDER = re.compile(r"\{\w+\}")


async def _set_up_repairs(hass: HomeAssistant) -> None:
    """Core's repairs, and the ``llm`` that serves its ``repairs__get_issues``
    to the component."""
    for domain in ("system_health", "repairs", "llm"):
        assert await async_setup_component(hass, domain, {})


def _create_issue(hass: HomeAssistant, issue_id: str, **kwargs: Any) -> None:
    """A ``homeassistant`` issue whose title and description use placeholders."""
    ir.async_create_issue(
        hass,
        "homeassistant",
        issue_id,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key="deprecated_yaml",
        translation_placeholders={"domain": "probe", "integration_title": "Probe"},
        **kwargs,
    )


async def _repairs(client: HomeAssistantClient, **kwargs: Any) -> dict[str, Any]:
    return await SystemTools(client).ha_get_system_health(include="repairs", **kwargs)


def _without_data(issues: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{k: v for k, v in issue.items() if k != "data"} for issue in issues]


async def test_with_the_component_repairs_are_cores_own_answer(
    hass: HomeAssistant,
    hass_admin_user: User,
    component_core_client: HomeAssistantClient,
) -> None:
    """Core's ``repairs__get_issues`` answer, the title and description Core
    translates included; the tool adds only Core's ``data`` and no warning."""
    await _set_up_repairs(hass)
    _create_issue(hass, "deprecated_yaml_probe")

    result = await _repairs(component_core_client)

    issues = result["repairs"]["issues"]
    assert _without_data(issues) == await cores_issues(
        hass, hass_admin_user, include_ignored=False
    )
    (issue,) = issues
    for field in ("title", "description"):
        assert "Probe" in issue[field]
        assert not _UNFILLED_PLACEHOLDER.search(issue[field])
    assert "dismissed_count" not in result["repairs"]
    assert "warnings" not in result


@pytest.mark.parametrize("include_dismissed", [False, True])
async def test_with_the_component_core_decides_on_the_dismissed_repairs(
    hass: HomeAssistant,
    hass_admin_user: User,
    component_core_client: HomeAssistantClient,
    include_dismissed: bool,
) -> None:
    await _set_up_repairs(hass)
    _create_issue(hass, "kept")
    _create_issue(hass, "dismissed")
    ir.async_ignore_issue(hass, "homeassistant", "dismissed", True)

    result = await _repairs(
        component_core_client, include_dismissed_repairs=include_dismissed
    )

    assert _without_data(result["repairs"]["issues"]) == await cores_issues(
        hass, hass_admin_user, include_ignored=include_dismissed
    )
    assert result["repairs"]["count"] == (2 if include_dismissed else 1)
    assert "dismissed_count" not in result["repairs"]


async def test_without_the_component_dismissed_repairs_are_left_out_unless_asked_for(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _set_up_repairs(hass)
    _create_issue(hass, "kept")
    _create_issue(hass, "dismissed")
    ir.async_ignore_issue(hass, "homeassistant", "dismissed", True)

    default = await _repairs(core_client)
    everything = await _repairs(core_client, include_dismissed_repairs=True)

    assert [i["issue_id"] for i in default["repairs"]["issues"]] == ["kept"]
    assert default["repairs"]["dismissed_count"] == 1
    assert {i["issue_id"] for i in everything["repairs"]["issues"]} == {
        "kept",
        "dismissed",
    }


async def test_a_disabled_entrys_repairs_stay_hidden_with_the_component(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    await _set_up_repairs(hass)
    mock_integration(hass, MockModule("repairs_probe"))
    entry = MockConfigEntry(
        domain="repairs_probe", disabled_by=ConfigEntryDisabler.USER
    )
    entry.add_to_hass(hass)
    _create_issue(hass, "shown")
    _create_issue(hass, "hidden", config_entry_id=entry.entry_id)

    result = await _repairs(component_core_client)

    assert [i["issue_id"] for i in result["repairs"]["issues"]] == ["shown"]


async def test_without_the_component_repairs_carry_no_texts_and_a_warning_says_so(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _set_up_repairs(hass)
    _create_issue(hass, "deprecated_yaml_probe")

    result = await _repairs(core_client)

    (issue,) = result["repairs"]["issues"]
    assert "title" not in issue
    assert issue["translation_placeholders"]["integration_title"] == "Probe"
    (warning,) = result["warnings"]
    assert "repairs carry no title or description" in warning
    assert COMPONENT_INSTALL_HINT in warning


async def test_a_failed_repairs_read_is_reported_in_the_section(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    assert await async_setup_component(hass, "system_health", {})

    result = await _repairs(core_client)

    assert result["repairs"]["error"]
    assert result["repairs"]["issues"] == []


async def test_a_refusal_of_cores_repairs_tool_is_the_section_error(
    hass: HomeAssistant, component_core_client: HomeAssistantClient
) -> None:
    """Without the repairs integration Core has no ``repairs__get_issues``; its
    refusal is the section's error, not zero repairs."""
    for domain in ("system_health", "llm"):
        assert await async_setup_component(hass, domain, {})

    result = await _repairs(component_core_client)

    assert "repairs__get_issues" in result["repairs"]["error"]
    assert result["repairs"]["issues"] == []


async def test_a_component_that_dropped_llm_tool_call_is_the_tools_error(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A component that advertises ``llm_tool_call`` but refuses it fails the
    tool, as any failed component command does: not a repairs error."""
    await _set_up_repairs(hass)
    _create_issue(hass, "deprecated_yaml_probe")
    monkeypatch.delitem(hass.data["websocket_api"], "ha_mcp_tools/llm_tool_call")

    with pytest.raises(ToolError) as exc_info:
        await _repairs(component_core_client)

    assert "llm_tool_call" in error_body(exc_info)["component_path"]


async def test_a_reply_without_cores_repairs_is_the_components_failure(
    core_client: HomeAssistantClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reply carrying neither Core's repairs nor what its tool raised is a
    failed component call, not zero repairs."""

    async def refused(client: Any, command: str, **params: Any) -> dict[str, Any]:
        return {"refused": "read_only"}

    monkeypatch.setattr(component_api, "ask_component", refused)

    with pytest.raises(ToolError) as exc_info:
        await core_repairs(core_client, include_ignored=False)

    assert "llm_tool_call" in error_body(exc_info)["component_path"]


async def test_without_the_component_no_repairs_need_no_warning(
    hass: HomeAssistant, core_client: HomeAssistantClient
) -> None:
    await _set_up_repairs(hass)

    result = await _repairs(core_client)

    assert result["repairs"]["count"] == 0
    assert not any("repairs carry" in w for w in result.get("warnings", []))


@pytest.mark.legacy_component_fallback
async def test_with_the_fallback_an_outdated_component_says_to_update_it(
    hass: HomeAssistant,
    component_core_client: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without ``llm_tool_call`` the repairs' missing text points to the
    component's update, not to an install."""
    await _set_up_repairs(hass)
    _create_issue(hass, "deprecated_yaml_probe")
    older_component(monkeypatch, "llm_tool_call")

    result = await _repairs(component_core_client)

    assert any(
        "repairs carry no title or description" in w and "Update it" in w
        for w in result["warnings"]
    )


async def test_a_repair_whose_data_core_refuses_is_named_in_a_warning(
    hass: HomeAssistant,
    either_route: HomeAssistantClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _set_up_repairs(hass)
    _create_issue(hass, "deprecated_yaml_probe")
    monkeypatch.delitem(hass.data["websocket_api"], "repairs/get_issue_data")

    result = await _repairs(either_route)

    assert result["repairs"]["count"] == 1
    assert any("homeassistant.deprecated_yaml_probe" in w for w in result["warnings"])


async def test_repairs_carry_the_data_the_repairs_page_reads(
    hass: HomeAssistant, either_route: HomeAssistantClient
) -> None:
    await _set_up_repairs(hass)
    _create_issue(hass, "with_data", data={"flow_id": "reauth-flow"})
    _create_issue(hass, "without_data")

    result = await _repairs(either_route)

    data = {i["issue_id"]: i["data"] for i in result["repairs"]["issues"]}
    assert data == {"with_data": {"flow_id": "reauth-flow"}, "without_data": None}
